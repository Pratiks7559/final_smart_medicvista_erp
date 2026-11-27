from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, logout, authenticate
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Sum, Count, F, Q, Func, Value, Avg, Case, When, FloatField, DecimalField
from core.year_filter_utils import apply_year_filter, get_financial_year_label

# Landing page view
def landing_page(request):
    """Display the intro/landing page before login"""
    return render(request, 'landing.html', {'title': 'Welcome to MedicVista'})

def landing2_page(request):
    """Display landing2 page"""
    return render(request, 'landing2.html', {'title': 'MedicVista - Natural Herbal Solutions'})

def landing3_page(request):
    """Display landing3 page"""
    return render(request, 'landing3.html', {'title': 'MedicVista - Future of Wellness'})
from django.db.models.functions import TruncMonth, TruncYear, Coalesce
from django.http import JsonResponse, HttpResponse
from django.utils import timezone
from django.core.paginator import Paginator
from django.urls import reverse
from datetime import datetime, timedelta
import json
import csv
from django.db import transaction
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from .models import (
    Web_User, Pharmacy_Details, ProductMaster, SupplierMaster, CustomerMaster,
    InvoiceMaster, InvoicePaid, PurchaseMaster, SalesInvoiceMaster, SalesMaster,
    SalesInvoicePaid, ProductRateMaster, ReturnInvoiceMaster, PurchaseReturnInvoicePaid,
    ReturnCreditAdjustment, SupplierAdvance, CustomerAdvance, AdvanceLedger,
    ReturnPurchaseMaster, ReturnSalesInvoiceMaster, ReturnSalesInvoicePaid, ReturnSalesMaster,
    SalesReturnCreditAdjustment, SaleRateMaster, InvoiceSeries, SupplierChallanMaster, InventoryTransaction
)
from .customer_settlement import (
    apply_customer_advance,
    apply_customer_advance as apply_customer_advance_to_invoice,
    apply_customer_return_credit,
    customer_available_advance,
    customer_return_credit_balances,
)


from .forms import (
    LoginForm, UserRegistrationForm, UserUpdateForm, PharmacyDetailsForm, ProductForm,
    SupplierForm, CustomerForm, InvoiceForm, InvoicePaymentForm, PurchaseForm,
    SalesInvoiceForm, SalesForm, SalesPaymentForm, ProductRateForm,
    PurchaseReturnInvoiceForm, PurchaseReturnForm, SalesReturnInvoiceForm, SalesReturnForm,
    SaleRateForm, SalesReturnPaymentForm, PaymentForm, ReceiptForm
)
from .unified_payment_view import add_unified_payment, search_supplier_invoices, search_customer_invoices, get_supplier_pending_invoices, get_customer_pending_invoices, advance_ledger_view
from .utils import get_stock_status, get_batch_stock_status, generate_invoice_pdf, generate_sales_invoice_pdf, get_avg_mrp, parse_expiry_date, generate_sales_invoice_number
from .date_utils import parse_ddmmyyyy_date, format_date_for_display, format_date_for_backend, convert_legacy_dates
from .low_stock_views import low_stock_update, update_low_stock_item, bulk_update_low_stock

def _supplier_outstanding_total(invoices=None):
    invoice_queryset = invoices if invoices is not None else InvoiceMaster.objects.all()
    invoice_queryset = invoice_queryset.prefetch_related('applied_return_credits')
    return sum(float(invoice.balance_due or 0) for invoice in invoice_queryset)


def _apply_sales_invoice_edit_settlements(
    invoice,
    payment_mode,
    apply_return_credit=False,
    apply_customer_advance=False,
):
    payment_mode = (payment_mode or '').strip().lower()
    if payment_mode not in {'cash', 'credit'}:
        raise ValueError('Select Cash or Credit as the payment mode.')

    initial_cash_payments = list(
        SalesInvoicePaid.objects.select_for_update().filter(
            sales_ip_invoice_no=invoice,
            sales_payment_mode__iexact='cash',
            sales_payment_ref_no='',
        ).order_by('sales_payment_date', 'sales_payment_id')
    )
    initial_cash_date = (
        initial_cash_payments[0].sales_payment_date
        if initial_cash_payments else invoice.sales_invoice_date
    )
    for payment in initial_cash_payments:
        payment.delete()

    invoice.refresh_from_db()
    if Decimal(str(invoice.sales_invoice_total or 0)) + Decimal('0.01') < (
        Decimal(str(invoice.sales_invoice_paid or 0))
        + Decimal(str(invoice.return_credit_adjusted or 0))
    ):
        raise ValueError(
            'Invoice total cannot be less than existing payments and return credit already applied.'
        )

    if apply_return_credit:
        return_credit_balances = customer_return_credit_balances(
            invoice.customerid,
            lock=True,
        )
        available_credit = sum(
            (amount for _, amount in return_credit_balances),
            Decimal('0.00'),
        )
        if available_credit <= 0:
            raise ValueError('This customer has no available sales-return credit.')
        apply_customer_return_credit(
            invoice,
            min(available_credit, Decimal(str(invoice.balance_due))),
            return_credit_balances,
        )

    if apply_customer_advance:
        available_advance = customer_available_advance(invoice.customerid)
        if available_advance <= 0:
            raise ValueError('This customer has no available advance.')
        apply_customer_advance_to_invoice(
            invoice,
            min(available_advance, Decimal(str(invoice.balance_due))),
        )

    if payment_mode == 'cash' and invoice.balance_due > 0.005:
        SalesInvoicePaid.objects.create(
            sales_ip_invoice_no=invoice,
            sales_payment_date=initial_cash_date,
            sales_payment_amount=round(float(invoice.balance_due), 2),
            sales_payment_mode='Cash',
            sales_payment_ref_no='',
        )
    invoice.refresh_from_db()


def _apply_invoice_edit_settlements(
    invoice,
    payment_mode,
    apply_return_credit=False,
    apply_supplier_advance=False,
):
    payment_mode = (payment_mode or '').strip().lower()
    if payment_mode not in {'cash', 'credit'}:
        raise ValueError('Select Cash or Credit as the payment mode.')

    initial_cash_payments = list(
        InvoicePaid.objects.select_for_update().filter(
            ip_invoiceid=invoice,
            payment_mode__iexact='cash',
            payment_ref_no='',
        ).order_by('payment_date', 'payment_id')
    )
    initial_cash_date = (
        initial_cash_payments[0].payment_date
        if initial_cash_payments else invoice.invoice_date
    )
    for payment in initial_cash_payments:
        payment.delete()

    invoice.refresh_from_db()
    if Decimal(str(invoice.invoice_total or 0)) + Decimal('0.01') < (
        Decimal(str(invoice.invoice_paid or 0))
        + Decimal(str(invoice.return_credit_adjusted or 0))
    ):
        raise ValueError(
            'Invoice total cannot be less than existing payments and return credit already applied.'
        )

    from .combined_invoice_view import (
        _apply_supplier_return_credit,
        _auto_adjust_advance,
        _supplier_return_credit_balances,
    )

    if apply_return_credit:
        return_credit_balances = _supplier_return_credit_balances(
            invoice.supplierid,
            lock=True,
        )
        available_return_credit = sum(
            (amount for _, amount in return_credit_balances),
            Decimal('0.00'),
        )
        if available_return_credit <= 0:
            raise ValueError(
                'This supplier has no available Purchase Return Debit Note to apply.'
            )
        credit_limit = min(
            available_return_credit,
            max(Decimal('0.00'), Decimal(str(invoice.balance_due))),
        )
        if credit_limit > 0:
            _apply_supplier_return_credit(
                invoice,
                credit_limit,
                return_credit_balances,
            )

    if apply_supplier_advance:
        available_advance = Decimal(str(
            SupplierAdvance.objects.filter(
                supplier=invoice.supplierid,
                amount__gt=0,
            ).aggregate(total=Sum('amount'))['total'] or 0
        ))
        if available_advance <= 0:
            raise ValueError('This supplier has no available advance to apply.')
        advance_limit = min(
            available_advance,
            max(Decimal('0.00'), Decimal(str(invoice.balance_due))),
        )
        if advance_limit > 0:
            _auto_adjust_advance(invoice, advance_limit)

    invoice.refresh_from_db()
    if payment_mode == 'cash' and invoice.balance_due > 0.005:
        InvoicePaid.objects.create(
            ip_invoiceid=invoice,
            payment_date=initial_cash_date,
            payment_amount=round(float(invoice.balance_due), 2),
            payment_mode='Cash',
            payment_ref_no='',
        )
    invoice.refresh_from_db()


def _restore_supplier_advance_payment(payment):
    advance = payment.supplier_advance
    if advance is None:
        matches = list(SupplierAdvance.objects.select_for_update().filter(
            supplier=payment.ip_invoiceid.supplierid,
            reference_no=payment.payment_ref_no or '',
        )[:2])
        advance = matches[0] if len(matches) == 1 else None
    if advance is None:
        advance = SupplierAdvance.objects.create(
            supplier=payment.ip_invoiceid.supplierid,
            amount=0,
            payment_date=payment.payment_date,
            payment_mode='cash',
            reference_no='',
            narration=(
                f'Advance restored after deleting Invoice '
                f'{payment.ip_invoiceid.invoice_no}'
            ),
        )
    else:
        advance = SupplierAdvance.objects.select_for_update().get(pk=advance.pk)
    advance.amount += payment.payment_amount
    advance.save(update_fields=['amount'])


def _restore_advance_payments_before_invoice_delete(invoice):
    payments = list(
        InvoicePaid.objects.select_for_update().filter(
            ip_invoiceid=invoice,
            payment_mode__iexact='Supplier Advance',
        ).select_related('supplier_advance')
    )
    for payment in payments:
        _restore_supplier_advance_payment(payment)

    if SupplierAdvance.objects.filter(
        origin_invoice=invoice,
        applications__isnull=False,
    ).exclude(applications__ip_invoiceid=invoice).exists():
        raise ValueError(
            "This invoice's advance has already been applied to another invoice. "
            "Remove those applications first."
        )

    AdvanceLedger.objects.filter(
        party_type='supplier',
        supplier=invoice.supplierid,
        entry_type='adjusted',
        invoice_ref=invoice.invoice_no,
        invoice_payment__isnull=True,
    ).delete()


def _customer_advance_adjustment_entry(payment):
    invoice = payment.sales_ip_invoice_no
    entries = AdvanceLedger.objects.filter(
        party_type='customer',
        customer=invoice.customerid,
        entry_type='adjusted',
        invoice_ref=invoice.sales_invoice_no,
        entry_date=payment.sales_payment_date,
    ).order_by('ledger_id')
    payment_amount = float(payment.sales_payment_amount or 0)
    return next(
        (
            entry for entry in entries
            if abs(float(entry.amount or 0) - payment_amount) <= 0.005
        ),
        None,
    )


def _is_customer_advance_payment(payment):
    return (
        (payment.sales_payment_mode or '').strip().lower() == 'customer advance'
        or _customer_advance_adjustment_entry(payment) is not None
    )


def _restore_customer_advance_payment(payment):
    invoice = payment.sales_ip_invoice_no
    reference_no = payment.sales_payment_ref_no or ''
    advance = payment.customer_advance
    if advance is not None:
        advance = CustomerAdvance.objects.select_for_update().get(pk=advance.pk)
    else:
        matches = list(
            CustomerAdvance.objects.select_for_update().filter(
                customer=invoice.customerid,
                reference_no=reference_no,
            ).order_by('receipt_date', 'advance_id')[:2]
        )
        advance = matches[0] if len(matches) == 1 else None
    if advance is None:
        advance = CustomerAdvance.objects.create(
            customer=invoice.customerid,
            amount=payment.sales_payment_amount,
            receipt_date=payment.sales_payment_date,
            receipt_mode=(
                payment.sales_payment_mode
                if (payment.sales_payment_mode or '').strip().lower() != 'customer advance'
                else 'cash'
            ),
            reference_no=reference_no,
            narration=(
                f'Advance restored after removing Invoice '
                f'{invoice.sales_invoice_no} settlement'
            ),
        )
    else:
        advance.amount += payment.sales_payment_amount
        advance.save(update_fields=['amount'])

    adjustment_entry = _customer_advance_adjustment_entry(payment)
    if adjustment_entry:
        adjustment_entry.delete()


def _restore_customer_advance_payments_before_invoice_delete(invoice):
    payments = list(
        SalesInvoicePaid.objects.select_for_update().filter(
            sales_ip_invoice_no=invoice
        ).order_by('sales_payment_id')
    )
    for payment in payments:
        if _is_customer_advance_payment(payment):
            _restore_customer_advance_payment(payment)

    AdvanceLedger.objects.filter(
        party_type='customer',
        customer=invoice.customerid,
        entry_type='adjusted',
        invoice_ref=invoice.sales_invoice_no,
    ).delete()


# Authentication views
def login_view(request):
    if request.user.is_authenticated:
        return redirect('invoice_list')
    if request.method == 'POST':
        form = LoginForm(request, data=request.POST)
        if form.is_valid():
            username = form.cleaned_data.get('username')
            password = form.cleaned_data.get('password')
            user = authenticate(username=username, password=password)
            if user is not None:
                login(request, user)
                messages.success(request, f"Welcome back, {user.get_full_name()}!")
                return redirect('invoice_list')
            else:
                messages.error(request, "Invalid username or password.")
        else:
            messages.error(request, "Invalid username or password.")
    else:
        form = LoginForm()
        
    context = {
        'form': form,
        'title': 'Login'
    }
    return render(request, 'login.html', context)
def logout_view(request):
    if request.method == 'POST':
        backup_choice = request.POST.get('backup', 'no')
        if backup_choice == 'yes':
            from django.http import JsonResponse
            from .backup_views import create_backup_file
            try:
                backup_filename = create_backup_file()
            except Exception:
                import logging
                logging.getLogger(__name__).exception('Backup creation failed during logout')
                logout(request)
                return JsonResponse({
                    'success': False,
                    'error': 'Backup could not be created. You have been logged out.',
                }, status=500)
            backup_url = reverse('download_backup_and_logout', args=[backup_filename])
            return JsonResponse({'success': True, 'backup_url': backup_url})
        logout(request)
        messages.info(request, "You have successfully logged out.")
        return redirect('login')
    return render(request, 'logout_confirm.html')

def download_backup_and_logout(request, filename):
    from django.http import FileResponse
    import os
    from django.conf import settings
    filepath = os.path.join(settings.BASE_DIR, 'backups', filename)
    if os.path.basename(filename) == filename and os.path.isfile(filepath):
        response = FileResponse(open(filepath, 'rb'), as_attachment=True)
        response['Content-Type'] = 'application/sql'
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        logout(request)
        return response
    logout(request)
    return redirect('login')
@login_required
def register_user(request):
    if not request.user.user_type == 'admin':
        messages.error(request, "You don't have permission to access this page.")
        return redirect('dashboard')
    if request.method == 'POST':
        form = UserRegistrationForm(request.POST, request.FILES)
        if form.is_valid():
            user = form.save(commit=False)
            if 'path' in request.FILES:
                user.path = request.FILES['path']
            user.save()
            messages.success(request, f"Account created for {user.username}!")
            return redirect('user_list')
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f"{field}: {error}")
    else:
        form = UserRegistrationForm()
    
    context = {
        'form': form,
        'title': 'Register User'
    }
    return render(request, 'profile.html', context)

@login_required
def user_list(request):
    if not request.user.user_type == 'admin':
        messages.error(request, "You don't have permission to access this page.")
        return redirect('dashboard')
    
    users = Web_User.objects.all().order_by('username')
    
    context = {
        'users': users,
        'title': 'User List'
    }
    return render(request, 'user_list.html', context)

@login_required
def update_user(request, pk):
    if not request.user.user_type == 'admin' and not request.user.id == pk:
        messages.error(request, "You don't have permission to access this page.")
        return redirect('dashboard')
    
    user = get_object_or_404(Web_User, id=pk)
    
    if request.method == 'POST':
        form = UserUpdateForm(request.POST, request.FILES, instance=user)
        if form.is_valid():
            user = form.save(commit=False)
            if 'path' in request.FILES:
                user.path = request.FILES['path']
            user.save()
            messages.success(request, f"Account updated for {user.username}!")
            if request.user.user_type == 'admin':
                return redirect('user_list')
            else:
                return redirect('profile')
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f"{field}: {error}")
    else:
        form = UserUpdateForm(instance=user)
    
    context = {
        'form': form,
        'user': user,
        'profile_username': user.get_username() or '',
        'title': 'Update User'
    }
    return render(request, 'profile.html', context)

@login_required
def profile(request):
    return update_user(request, request.user.id)

# Dashboard
@login_required
def dashboard(request):
    from django.db.models import OuterRef, Subquery, FloatField
    from django.db.models.functions import Coalesce
    from .year_filter_utils import get_current_financial_year, get_financial_year_dates

    product_count = ProductMaster.objects.count()
    supplier_count = SupplierMaster.objects.count()
    customer_count = CustomerMaster.objects.count()

    today = timezone.now().date()
    current_month_start = today.replace(day=1)

    # FY info for display
    selected_year = request.session.get('selected_year', get_current_financial_year())
    fy_start, fy_end = get_financial_year_dates(selected_year)
    fy_label = f"FY {selected_year}-{str(selected_year + 1)[2:]}"

    # Subquery for sales total
    sales_total_sub = SalesMaster.objects.filter(
        sales_invoice_no=OuterRef('sales_invoice_no')
    ).values('sales_invoice_no').annotate(
        t=Sum('sale_total_amount', output_field=FloatField())
    ).values('t')

    # Recent Sales
    recent_sales = SalesInvoiceMaster.objects.select_related('customerid').annotate(
        annotated_total=Coalesce(Subquery(sales_total_sub, output_field=FloatField()), 0.0)
    ).order_by('-sales_invoice_date')
    recent_sales = apply_year_filter(recent_sales, request, 'sales_invoice_date')[:5]

    # Recent Purchases
    recent_purchases = InvoiceMaster.objects.select_related('supplierid').order_by('-invoice_date')
    recent_purchases = apply_year_filter(recent_purchases, request, 'invoice_date')[:5]

    # Monthly Sales
    monthly_sales_invoice_nos = apply_year_filter(
        SalesInvoiceMaster.objects.filter(sales_invoice_date__gte=current_month_start),
        request, 'sales_invoice_date'
    ).values_list('sales_invoice_no', flat=True)
    monthly_sales = SalesMaster.objects.filter(
        sales_invoice_no__in=monthly_sales_invoice_nos
    ).aggregate(total=Sum('sale_total_amount'))['total'] or 0

    # Monthly Purchases
    monthly_purchases = apply_year_filter(
        InvoiceMaster.objects.filter(invoice_date__gte=current_month_start),
        request, 'invoice_date'
    ).aggregate(total=Sum('invoice_total'))['total'] or 0

    # Today Sales
    today_invoice_nos = apply_year_filter(
        SalesInvoiceMaster.objects.filter(sales_invoice_date=today),
        request, 'sales_invoice_date'
    ).values_list('sales_invoice_no', flat=True)
    today_sales = SalesMaster.objects.filter(
        sales_invoice_no__in=today_invoice_nos
    ).aggregate(total=Sum('sale_total_amount'))['total'] or 0

    # Today Purchases
    today_purchases = apply_year_filter(
        InvoiceMaster.objects.filter(invoice_date=today),
        request, 'invoice_date'
    ).aggregate(total=Sum('invoice_total'))['total'] or 0

    today_profit = today_sales - today_purchases
    monthly_profit = monthly_sales - monthly_purchases

    # FY Total Sales & Purchases
    fy_sales_invoice_nos = apply_year_filter(
        SalesInvoiceMaster.objects.all(), request, 'sales_invoice_date'
    ).values_list('sales_invoice_no', flat=True)
    fy_total_sales = SalesMaster.objects.filter(
        sales_invoice_no__in=fy_sales_invoice_nos
    ).aggregate(total=Sum('sale_total_amount'))['total'] or 0

    fy_total_purchases = apply_year_filter(
        InvoiceMaster.objects.all(), request, 'invoice_date'
    ).aggregate(total=Sum('invoice_total'))['total'] or 0

    fy_profit = fy_total_sales - fy_total_purchases

    # Total Receivable (only positive balances)
    receivable_invoices = apply_year_filter(
        SalesInvoiceMaster.objects.all().prefetch_related('applied_return_credits'),
        request,
        'sales_invoice_date',
    )
    total_receivable = 0
    for invoice in receivable_invoices:
        invoice_balance = float(invoice.balance_due or 0)
        if invoice_balance > 0.005:
            total_receivable += invoice_balance

    # Total Payable (only positive balances)
    payable_invoices = apply_year_filter(
        InvoiceMaster.objects.all(), request, 'invoice_date'
    )
    total_payable = sum(
        balance for balance in (
            float(invoice.balance_due or 0)
            for invoice in payable_invoices.prefetch_related('applied_return_credits')
        )
        if balance > 0.5
    )

    context = {
        'title': 'Dashboard',
        'product_count': product_count,
        'supplier_count': supplier_count,
        'customer_count': customer_count,
        'recent_sales': recent_sales,
        'recent_purchases': recent_purchases,
        'monthly_sales': monthly_sales,
        'monthly_purchases': monthly_purchases,
        'today_sales': today_sales,
        'today_purchases': today_purchases,
        'today_profit': today_profit,
        'monthly_profit': monthly_profit,
        'fy_total_sales': fy_total_sales,
        'fy_total_purchases': fy_total_purchases,
        'fy_profit': fy_profit,
        'total_receivable': total_receivable,
        'total_payable': total_payable,
        'fy_label': fy_label,
        'fy_start': fy_start,
        'fy_end': fy_end,
    }
    return render(request, 'dashboard.html', context)

def _get_product_batch_history_data(product_id):
    from .models import CustomerChallanMaster, StockIssueDetail

    product = get_object_or_404(ProductMaster, productid=product_id)
    transactions = list(InventoryTransaction.objects.filter(
        product=product,
    ).order_by('transaction_date', 'transaction_id'))

    invoice_dates = {}
    purchase_ids = [t.reference_id for t in transactions if t.reference_type == 'INVOICE' and t.transaction_type == 'PURCHASE']
    sale_ids = [t.reference_id for t in transactions if t.reference_type == 'INVOICE' and t.transaction_type == 'SALE']
    purchase_return_ids = [t.reference_id for t in transactions if t.reference_type == 'INVOICE' and t.transaction_type == 'PURCHASE_RETURN']
    sales_return_ids = [t.reference_id for t in transactions if t.reference_type == 'INVOICE' and t.transaction_type == 'SALES_RETURN']
    supplier_challan_ids = [t.reference_id for t in transactions if t.reference_type == 'CHALLAN' and t.transaction_type == 'SUPPLIER_CHALLAN']
    customer_challan_ids = [t.reference_id for t in transactions if t.reference_type == 'CHALLAN' and t.transaction_type == 'CUSTOMER_CHALLAN']
    issue_ids = [t.reference_id for t in transactions if t.reference_type == 'ISSUE']

    invoice_dates.update({
        ('PURCHASE', row.purchaseid): row.product_invoiceid.invoice_date
        for row in PurchaseMaster.objects.filter(purchaseid__in=purchase_ids).select_related('product_invoiceid')
    })
    invoice_dates.update({
        ('SALE', row.id): row.sales_invoice_no.sales_invoice_date
        for row in SalesMaster.objects.filter(id__in=sale_ids).select_related('sales_invoice_no')
    })
    invoice_dates.update({
        ('PURCHASE_RETURN', row.returnpurchaseid): row.returninvoiceid.returninvoice_date
        for row in ReturnPurchaseMaster.objects.filter(returnpurchaseid__in=purchase_return_ids).select_related('returninvoiceid')
    })
    invoice_dates.update({
        ('SALES_RETURN', row.return_sales_id): row.return_sales_invoice_no.return_sales_invoice_date
        for row in ReturnSalesMaster.objects.filter(return_sales_id__in=sales_return_ids).select_related('return_sales_invoice_no')
    })
    invoice_dates.update({
        ('SUPPLIER_CHALLAN', row.challan_id): row.product_challan_id.challan_date
        for row in SupplierChallanMaster.objects.filter(challan_id__in=supplier_challan_ids).select_related('product_challan_id')
    })
    invoice_dates.update({
        ('CUSTOMER_CHALLAN', row.customer_challan_master_id): row.customer_challan_id.customer_challan_date
        for row in CustomerChallanMaster.objects.filter(customer_challan_master_id__in=customer_challan_ids).select_related('customer_challan_id')
    })
    invoice_dates.update({
        ('STOCK_ISSUE', row.detail_id): row.issue.issue_date
        for row in StockIssueDetail.objects.filter(detail_id__in=issue_ids).select_related('issue')
    })

    def get_invoice_date(transaction):
        return invoice_dates.get(
            (transaction.transaction_type, transaction.reference_id),
            transaction.transaction_date.date(),
        )

    def financial_year_label(value):
        start_year = value.year if value.month >= 4 else value.year - 1
        return f'{start_year}-{str(start_year + 1)[-2:]}'

    grouped_transactions = {}
    for transaction in transactions:
        invoice_date = get_invoice_date(transaction)
        transaction.invoice_date = invoice_date
        fy_label = financial_year_label(invoice_date)
        fy_start_year = invoice_date.year if invoice_date.month >= 4 else invoice_date.year - 1
        grouped_transactions.setdefault((fy_start_year, fy_label), []).append(transaction)

    batch_summary = {}
    for (fy_start_year, fy_label), fy_transactions in grouped_transactions.items():
        for transaction in fy_transactions:
            summary = batch_summary.setdefault((fy_start_year, fy_label, transaction.batch_no), {
                'expiry': transaction.expiry_date,
                'first_date': transaction.invoice_date,
                'last_date': transaction.invoice_date,
                'quantity': 0.0,
                'free_quantity': 0.0,
                'movement_count': 0,
            })
            summary['first_date'] = min(summary['first_date'], transaction.invoice_date)
            summary['last_date'] = max(summary['last_date'], transaction.invoice_date)
            summary['quantity'] += float(transaction.quantity or 0)
            summary['free_quantity'] += float(transaction.free_quantity or 0)
            summary['movement_count'] += 1

    return product, grouped_transactions, batch_summary


@login_required
def product_history_detail(request):
    from .year_filter_utils import get_current_financial_year

    product_id = request.GET.get('product_id')
    if not product_id:
        return HttpResponse('Product is required.', status=400)

    product, grouped_transactions, batch_summary = _get_product_batch_history_data(product_id)
    selected_year = int(request.session.get('selected_year', get_current_financial_year()))
    scope = 'all' if request.GET.get('scope') == 'all' else 'fy'
    selected_fy_label = f'{selected_year}-{str(selected_year + 1)[-2:]}'
    financial_years = []
    for (fy_start_year, fy_label), fy_transactions in sorted(grouped_transactions.items()):
        if scope == 'fy' and fy_start_year != selected_year:
            continue
        financial_years.append({
            'label': fy_label,
            'transactions': sorted(fy_transactions, key=lambda item: (item.invoice_date, item.transaction_id)),
            'batch_summaries': [
                {
                    'batch_no': batch_no,
                    **summary,
                }
                for (summary_fy_start, summary_fy_label, batch_no), summary in sorted(batch_summary.items())
                if summary_fy_start == fy_start_year and summary_fy_label == fy_label
            ],
        })
    return render(request, 'reports/product_batch_history_detail.html', {
        'title': 'Product Batch History',
        'product': product,
        'financial_years': financial_years,
        'selected_year': selected_year,
        'selected_fy_label': selected_fy_label,
        'scope': scope,
    })


@login_required
def export_product_history_excel(request):
    """Export product batch history grouped by invoice financial year."""
    product_id = request.GET.get('product_id')
    if not product_id:
        return HttpResponse('Product is required.', status=400)

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    product, grouped_transactions, batch_summary = _get_product_batch_history_data(product_id)
    if request.GET.get('scope') == 'fy':
        from .year_filter_utils import get_current_financial_year

        selected_year = int(request.session.get('selected_year', get_current_financial_year()))
        grouped_transactions = {
            key: transactions
            for key, transactions in grouped_transactions.items()
            if key[0] == selected_year
        }
        batch_summary = {
            key: summary
            for key, summary in batch_summary.items()
            if key[0] == selected_year
        }
        report_period = f'FY {selected_year}-{str(selected_year + 1)[-2:]}'
        filename_period = f'FY{selected_year}-{str(selected_year + 1)[-2:]}'
    else:
        report_period = 'All Financial Years'
        filename_period = 'all_years'

    wb = Workbook()
    detail_ws = wb.active
    detail_ws.title = 'Transaction Details'
    summary_ws = wb.create_sheet('Batch Summary')
    header_fill = PatternFill('solid', fgColor='1F4E78')
    fy_fill = PatternFill('solid', fgColor='0F766E')
    header_font = Font(color='FFFFFF', bold=True)
    title_font = Font(size=14, bold=True, color='1F4E78')

    detail_ws.append([product.product_name, report_period])
    detail_ws['A1'].font = title_font
    detail_ws.append([])
    detail_headers = [
        'Invoice Date', 'Batch No', 'Expiry', 'Transaction Type', 'Reference No',
        'Quantity', 'Free Quantity', 'Rate', 'MRP', 'Total Value', 'Remarks'
    ]
    detail_row = 3
    for (fy_start_year, fy_label), fy_transactions in sorted(grouped_transactions.items()):
        fy_transactions = sorted(fy_transactions, key=lambda item: (item.invoice_date, item.transaction_id))
        detail_ws.cell(row=detail_row, column=1, value=f'Financial Year {fy_label}')
        detail_ws.cell(row=detail_row, column=1).fill = fy_fill
        detail_ws.cell(row=detail_row, column=1).font = header_font
        detail_ws.merge_cells(start_row=detail_row, start_column=1, end_row=detail_row, end_column=len(detail_headers))
        detail_row += 1
        detail_ws.append(detail_headers)
        for cell in detail_ws[detail_row]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center')
        detail_row += 1

        for transaction in fy_transactions:
            quantity = float(transaction.quantity or 0)
            free_quantity = float(transaction.free_quantity or 0)
            detail_ws.append([
                transaction.invoice_date.strftime('%d-%m-%Y'),
                transaction.batch_no,
                transaction.expiry_date,
                transaction.get_transaction_type_display(),
                transaction.reference_number,
                quantity,
                free_quantity,
                float(transaction.rate or 0),
                float(transaction.mrp or 0),
                float(transaction.total_value or 0),
                transaction.remarks or '',
            ])
            detail_row += 1
        detail_row += 1

    summary_ws.append([product.product_name, report_period])
    summary_ws['A1'].font = title_font
    summary_ws.append([])
    summary_headers = [
        'Batch No', 'Expiry', 'First Invoice Date', 'Last Invoice Date',
        'Net Quantity', 'Net Free Quantity', 'Movement Count'
    ]
    summary_row = 3
    current_summary_fy = None
    for (fy_start_year, fy_label, batch_no), summary in sorted(batch_summary.items()):
        if current_summary_fy != fy_label:
            summary_ws.cell(row=summary_row, column=1, value=f'Financial Year {fy_label}')
            summary_ws.cell(row=summary_row, column=1).fill = fy_fill
            summary_ws.cell(row=summary_row, column=1).font = header_font
            summary_ws.merge_cells(start_row=summary_row, start_column=1, end_row=summary_row, end_column=len(summary_headers))
            summary_row += 1
            summary_ws.append(summary_headers)
            for cell in summary_ws[summary_row]:
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal='center')
            summary_row += 1
            current_summary_fy = fy_label
        summary_ws.append([
            batch_no,
            summary['expiry'],
            summary['first_date'].strftime('%d-%m-%Y'),
            summary['last_date'].strftime('%d-%m-%Y'),
            summary['quantity'],
            summary['free_quantity'],
            summary['movement_count'],
        ])
        summary_row += 1
    
    if not grouped_transactions:
        detail_ws.append(['No batch history found'])
        summary_ws.append(['No batch history found'])

    for worksheet in (detail_ws, summary_ws):
        worksheet.freeze_panes = 'A5'
        for column_cells in worksheet.columns:
            width = min(max(len(str(cell.value or '')) for cell in column_cells) + 2, 28)
            worksheet.column_dimensions[get_column_letter(column_cells[0].column)].width = width

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = (
        f'attachment; filename="{product.product_name[:30]}_{filename_period}_batch_history.xlsx"'
    )
    wb.save(response)
    return response

# Pharmacy Details
@login_required
def pharmacy_details(request):
    if not request.user.user_type == 'admin':
        messages.error(request, "You don't have permission to access this page.")
        return redirect('dashboard')
        
    try:
        pharmacy = Pharmacy_Details.objects.first()
        form = PharmacyDetailsForm(instance=pharmacy)
    except Pharmacy_Details.DoesNotExist:
        pharmacy = None
        form = PharmacyDetailsForm()
    
    if request.method == 'POST':
        if pharmacy:
            form = PharmacyDetailsForm(request.POST, instance=pharmacy)
        else:
            form = PharmacyDetailsForm(request.POST)
        
        if form.is_valid():
            form.save()
            messages.success(request, "Pharmacy details updated successfully!")
            return redirect('pharmacy_details')
    
    context = {
        'form': form,
        'pharmacy': pharmacy,
        'title': 'Pharmacy Details'
    }
    return render(request, 'pharmacy_details.html', context)


# Product views
@login_required
def product_list(request):
    sort_by = request.GET.get('sort', 'productid')
    
    sort_options = {
        'name': 'product_name',
        'company': 'product_company', 
        'category': 'product_category',
        'productid': 'productid'
    }
    
    order_field = sort_options.get(sort_by, 'productid')
    products = ProductMaster.objects.only(
        'productid', 'product_name', 'product_company', 'product_packing',
        'product_category', 'product_barcode'
    ).order_by(order_field)

    search_query = request.GET.get('search', '').strip()
    if search_query:
        search_words = search_query.split()
        search_filter = Q()
        
        for word in search_words:
            word_filter = (
                Q(product_name__icontains=word) |
                Q(product_company__icontains=word) |
                Q(product_salt__icontains=word) |
                Q(product_packing__icontains=word) |
                Q(product_category__icontains=word) |
                Q(product_barcode__icontains=word)
            )
            search_filter &= word_filter
        
        products = products.filter(search_filter)
    
    paginator = Paginator(products, 30)
    page_number = request.GET.get('page')
    products_page = paginator.get_page(page_number)
    
    context = {
        'products': products_page,
        'search_query': search_query,
        'sort_by': sort_by,
        'sort_options': [
            ('productid', 'Product ID'),
            ('name', 'Product Name'),
            ('company', 'Company/Supplier'),
            ('category', 'Category')
        ],
        'title': 'Product List'
    }
    return render(request, 'products/product_list.html', context)

@login_required
def add_product(request):
    if request.method == 'POST':
        form = ProductForm(request.POST, request.FILES)
        if form.is_valid():
            product = form.save()
            messages.success(request, f"Product '{product.product_name}' added successfully!")
            return redirect('product_list')
    else:
        form = ProductForm()
    
    context = {
        'form': form,
        'title': 'Add Product'
    }
    return render(request, 'products/product_form.html', context)

@login_required
def update_product(request, pk):
    product = get_object_or_404(ProductMaster, productid=pk)
    
    if request.method == 'POST':
        form = ProductForm(request.POST, request.FILES, instance=product)
        if form.is_valid():
            form.save()
            messages.success(request, f"Product '{product.product_name}' updated successfully!")
            return redirect('product_list')
    else:
        form = ProductForm(instance=product)
    
    context = {
        'form': form,
        'product': product,
        'title': 'Update Product'
    }
    return render(request, 'products/product_form.html', context)

@login_required
def product_detail(request, pk):
    product = get_object_or_404(ProductMaster, productid=pk)

    from .year_filter_utils import apply_year_filter
    from .year_filter_utils import get_current_financial_year, get_financial_year_dates
    selected_year = request.session.get('selected_year', get_current_financial_year())
    fy_start, fy_end = get_financial_year_dates(selected_year)

    # Get stock status for the same financial year as the histories below.
    stock_info = get_stock_status(pk, fy_start, fy_end)

    # Get purchase history - filtered by FY
    purchases = PurchaseMaster.objects.filter(productid=pk).select_related('product_invoiceid').order_by('-product_invoiceid__invoice_date').values(
        'purchaseid', 'product_invoice_no', 'product_batch_no',
        'product_quantity', 'product_free_qty', 'product_purchase_rate',
        'product_MRP', 'product_expiry',
        'product_invoiceid__invoice_date', 'product_invoiceid__invoiceid'
    )
    purchases = apply_year_filter(purchases, request, 'product_invoiceid__invoice_date')

    # Get sales history - order by actual sales invoice date
    sales = SalesMaster.objects.filter(productid=pk).select_related('sales_invoice_no').order_by('-sales_invoice_no__sales_invoice_date').values(
        'id', 'product_batch_no', 'sale_quantity', 'sale_free_qty',
        'sale_rate', 'product_MRP', 'product_expiry',
        'sales_invoice_no__sales_invoice_no', 'sales_invoice_no__sales_invoice_date'
    )
    sales = apply_year_filter(sales, request, 'sales_invoice_no__sales_invoice_date')

    # Get rate history
    rates = ProductRateMaster.objects.filter(rate_productid=pk).order_by('-rate_date')
    
    context = {
        'product': product,
        'stock_info': stock_info,
        'selected_fy_label': f'{selected_year}-{str(int(selected_year) + 1)[-2:]}',
        'fy_end': fy_end,
        'purchases': purchases,
        'sales': sales,
        'rates': rates,
        'title': f'Product: {product.product_name}'
    }
    return render(request, 'products/product_detail.html', context)

@login_required
def bulk_upload_products(request):
    # Check if user is admin (case-insensitive)
    if not request.user.user_type.lower() in ['admin']:
        messages.error(request, "You don't have permission to access this page.")
        return redirect('product_list')
    
    if request.method == 'POST':
        csv_file = request.FILES.get('csv_file')
        
        if not csv_file:
            messages.error(request, "Please select a CSV file.")
            return redirect('bulk_upload_products')
        
        if not csv_file.name.endswith('.csv'):
            messages.error(request, "File must be a CSV.")
            return redirect('bulk_upload_products')
        
        # Process CSV file
        try:
            decoded_file = csv_file.read().decode('utf-8').splitlines()
            reader = csv.DictReader(decoded_file)
            
            success_count = 0
            error_count = 0
            errors = []
            
            for row in reader:
                try:
                    # Create or update product
                    barcode = row.get('product_barcode', '').strip() or None
                    product, created = ProductMaster.objects.update_or_create(
                        product_name=row.get('product_name', '').strip(),
                        product_company=row.get('product_company', '').strip(),
                        defaults={
                            'product_packing': row.get('product_packing', '').strip(),
                            'product_salt': row.get('product_salt', '').strip(),
                            'product_category': row.get('product_category', '').strip(),
                            'product_hsn': row.get('product_hsn', '').strip(),
                            'product_hsn_percent': row.get('product_hsn_percent', '').strip(),
                            'product_barcode': barcode,
                        }
                    )
                    success_count += 1
                except Exception as e:
                    error_count += 1
                    errors.append(f"Error on row {reader.line_num}: {str(e)}")
            
            if success_count > 0:
                messages.success(request, f"Successfully processed {success_count} products.")
            
            if error_count > 0:
                messages.warning(request, f"Encountered {error_count} errors during import.")
                for error in errors[:10]:  # Show first 10 errors
                    messages.error(request, error)
                if len(errors) > 10:
                    messages.error(request, f"... and {len(errors) - 10} more errors.")
            
            return redirect('product_list')
            
        except Exception as e:
            messages.error(request, f"Error processing CSV file: {str(e)}")
            return redirect('bulk_upload_products')
    
    # Generate a sample CSV for download
    if request.GET.get('sample'):
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="product_template.csv"'
        
        writer = csv.writer(response)
        writer.writerow([
            'product_name', 'product_company', 'product_packing', 
            'product_salt', 'product_category', 'product_hsn', 
            'product_hsn_percent'
        ])
        
        # Add sample row
        writer.writerow([
            'Paracetamol 500mg', 'ABC Pharma', '10x10',
            'Paracetamol', 'Analgesic', '30049099',
            '12'
        ])
        
        return response
    
    context = {
        'title': 'Bulk Upload Products'
    }
    return render(request, 'products/bulk_upload.html', context)

@login_required
def delete_product(request, pk):
    # Check if user is admin (case-insensitive)
    if not request.user.user_type.lower() in ['admin']:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': "You don't have permission to perform this action."})
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('product_list')
        
    product = get_object_or_404(ProductMaster, productid=pk)
    
    if request.method == 'POST':
        product_name = product.product_name
        try:
            product.delete()
            
            # Handle AJAX request
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': True, 
                    'message': f"Product '{product_name}' deleted successfully!"
                })
            
            messages.success(request, f"Product '{product_name}' deleted successfully!")
        except Exception as e:
            # Handle AJAX request
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': False, 
                    'error': f"Cannot delete product. It is referenced by other records. Error: {str(e)}"
                })
            
            messages.error(request, f"Cannot delete product. It is referenced by other records. Error: {str(e)}")
        return redirect('product_list')
    
    context = {
        'product': product,
        'title': 'Delete Product'
    }
    return render(request, 'products/product_confirm_delete.html', context)

# Supplier views
@login_required
def supplier_list(request):
    suppliers = SupplierMaster.objects.all().order_by('supplier_name')
    
    # Search functionality
    search_query = request.GET.get('search', '')
    if search_query:
        suppliers = suppliers.filter(
            Q(supplier_name__icontains=search_query) | 
            Q(supplier_mobile__icontains=search_query) |
            Q(supplier_emailid__icontains=search_query)
        )
    
    # Pagination
    paginator = Paginator(suppliers, 10)  # 10 suppliers per page
    page_number = request.GET.get('page')
    suppliers = paginator.get_page(page_number)
    
    context = {
        'suppliers': suppliers,
        'search_query': search_query,
        'title': 'Supplier List'
    }
    return render(request, 'suppliers/supplier_list.html', context)

@login_required
def search_suppliers_api(request):
    """API endpoint for supplier search suggestions"""
    query = request.GET.get('q', '').strip()
    
    if len(query) < 2:
        return JsonResponse({'suppliers': []})
    
    suppliers = SupplierMaster.objects.filter(
        Q(supplier_name__icontains=query) |
        Q(supplier_mobile__icontains=query) |
        Q(supplier_emailid__icontains=query)
    ).order_by('supplier_name')[:10]
    
    supplier_list = [{
        'id': s.supplierid,
        'name': s.supplier_name,
        'contact': s.supplier_mobile or s.supplier_emailid
    } for s in suppliers]
    
    return JsonResponse({'suppliers': supplier_list})

@login_required
def add_supplier(request):
    if request.method == 'POST':
        # Handle AJAX request
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            try:
                # Create supplier from POST data
                supplier = SupplierMaster.objects.create(
                    supplier_name=request.POST.get('supplier_name'),
                    supplier_type=request.POST.get('supplier_type', ''),
                    supplier_mobile=request.POST.get('supplier_mobile'),
                    supplier_whatsapp=request.POST.get('supplier_whatsapp', ''),
                    supplier_emailid=request.POST.get('supplier_emailid', ''),
                    supplier_spoc=request.POST.get('supplier_spoc', ''),
                    supplier_address=request.POST.get('supplier_address', ''),
                    supplier_dlno=request.POST.get('supplier_dlno', ''),
                    supplier_gstno=request.POST.get('supplier_gstno', ''),
                    supplier_bank=request.POST.get('supplier_bank', ''),
                    supplier_branch=request.POST.get('supplier_branch', ''),
                    supplier_bankaccountno=request.POST.get('supplier_bankaccountno', ''),
                    supplier_bankifsc=request.POST.get('supplier_bankifsc', ''),
                    supplier_upi=request.POST.get('supplier_upi', '')
                )
                
                return JsonResponse({
                    'success': True,
                    'supplier_id': supplier.supplierid,
                    'supplier_name': supplier.supplier_name,
                    'message': f"Supplier '{supplier.supplier_name}' added successfully!"
                })
                
            except Exception as e:
                return JsonResponse({
                    'success': False,
                    'error': str(e)
                })
        
        # Handle regular form submission
        form = SupplierForm(request.POST)
        if form.is_valid():
            supplier = form.save()
            messages.success(request, f"Supplier '{supplier.supplier_name}' added successfully!")
            return redirect('supplier_list')
    else:
        form = SupplierForm()
    
    context = {
        'form': form,
        'title': 'Add Supplier'
    }
    return render(request, 'suppliers/supplier_form.html', context)

@login_required
def update_supplier(request, pk):
    supplier = get_object_or_404(SupplierMaster, supplierid=pk)
    
    if request.method == 'POST':
        form = SupplierForm(request.POST, instance=supplier)
        if form.is_valid():
            form.save()
            messages.success(request, f"Supplier '{supplier.supplier_name}' updated successfully!")
            return redirect('supplier_list')
    else:
        form = SupplierForm(instance=supplier)
    
    context = {
        'form': form,
        'supplier': supplier,
        'title': 'Update Supplier'
    }
    return render(request, 'suppliers/supplier_form.html', context)

@login_required
def supplier_detail(request, pk):
    supplier = get_object_or_404(SupplierMaster, supplierid=pk)
    
    # Get invoices for this supplier filtered by selected financial year
    all_invoices = InvoiceMaster.objects.filter(supplierid=pk).prefetch_related(
        'applied_return_credits'
    ).order_by('-invoice_date')
    invoices = all_invoices
    invoices = apply_year_filter(invoices, request, 'invoice_date')

    all_fy_groups = {}
    for invoice in all_invoices:
        financial_year = get_financial_year_label(invoice.invoice_date)
        group = all_fy_groups.setdefault(financial_year, {
            'year': financial_year,
            'invoices': [],
            'total_amount': 0,
            'total_paid': 0,
            'balance': 0,
        })
        amount = invoice.invoice_total or 0
        paid = invoice.invoice_paid or 0
        group['invoices'].append({
            'invoice': invoice,
            'amount': amount,
            'paid': paid,
            'balance': invoice.balance_due,
        })
        group['total_amount'] += amount
        group['total_paid'] += paid
        group['balance'] += invoice.balance_due
    
    # Calculate total purchase and payment amounts
    total_purchase = invoices.aggregate(Sum('invoice_total'))['invoice_total__sum'] or 0
    total_paid = invoices.aggregate(Sum('invoice_paid'))['invoice_paid__sum'] or 0
    balance = sum(invoice.balance_due for invoice in invoices)
    
    context = {
        'supplier': supplier,
        'invoices': invoices,
        'all_fy_groups': list(all_fy_groups.values()),
        'total_purchase': total_purchase,
        'total_paid': total_paid,
        'balance': balance,
        'title': f'Supplier: {supplier.supplier_name}'
    }
    return render(request, 'suppliers/supplier_detail.html', context)

@login_required
def delete_supplier(request, pk):
    # Check if user is admin (case-insensitive)
    if not request.user.user_type.lower() in ['admin']:
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('supplier_list')
        
    supplier = get_object_or_404(SupplierMaster, supplierid=pk)
    
    if request.method == 'POST':
        supplier_name = supplier.supplier_name
        try:
            supplier.delete()
            messages.success(request, f"Supplier '{supplier_name}' deleted successfully!")
        except Exception as e:
            messages.error(request, f"Cannot delete supplier. It is referenced by other records. Error: {str(e)}")
        return redirect('supplier_list')
    
    context = {
        'supplier': supplier,
        'title': 'Delete Supplier'
    }
    return render(request, 'suppliers/supplier_confirm_delete.html', context)

# Customer views
@login_required
def customer_list(request):
    customers = CustomerMaster.objects.all().order_by('customer_name')
    
    # Search functionality
    search_query = request.GET.get('search', '')
    if search_query:
        customers = customers.filter(
            Q(customer_name__icontains=search_query) | 
            Q(customer_mobile__icontains=search_query) |
            Q(customer_emailid__icontains=search_query)
        )
    
    # Pagination
    paginator = Paginator(customers, 10)  # 10 customers per page
    page_number = request.GET.get('page')
    customers = paginator.get_page(page_number)
    
    context = {
        'customers': customers,
        'search_query': search_query,
        'title': 'Customer List'
    }
    return render(request, 'customers/customer_list.html', context)

@login_required
def search_customers_api(request):
    """API endpoint for customer search suggestions"""
    query = request.GET.get('q', '').strip()
    
    if len(query) < 2:
        return JsonResponse({'customers': []})
    
    customers = CustomerMaster.objects.filter(
        Q(customer_name__icontains=query) |
        Q(customer_mobile__icontains=query) |
        Q(customer_emailid__icontains=query)
    ).order_by('customer_name')[:10]
    
    customer_list = [{
        'id': c.customerid,
        'name': c.customer_name,
        'contact': c.customer_mobile or c.customer_emailid,
        'type': c.customer_type
    } for c in customers]
    
    return JsonResponse({'customers': customer_list})

@login_required
def add_customer(request):
    if request.method == 'POST':
        # Handle AJAX request
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            try:
                # Create customer from POST data
                customer = CustomerMaster.objects.create(
                    customer_name=request.POST.get('customer_name'),
                    customer_type=request.POST.get('customer_type'),
                    customer_mobile=request.POST.get('customer_mobile'),
                    customer_whatsapp=request.POST.get('customer_whatsapp'),
                    customer_emailid=request.POST.get('customer_emailid'),
                    customer_spoc=request.POST.get('customer_spoc'),
                    customer_address=request.POST.get('customer_address'),
                    customer_dlno=request.POST.get('customer_dlno'),
                    customer_gstno=request.POST.get('customer_gstno'),
                    customer_food_license_no=request.POST.get('customer_food_license_no'),
                    customer_credit_days=int(request.POST.get('customer_credit_days', 0))
                )
                
                return JsonResponse({
                    'success': True,
                    'customer_id': customer.customerid,
                    'customer_name': customer.customer_name,
                    'message': f"Customer '{customer.customer_name}' added successfully!"
                })
                
            except Exception as e:
                return JsonResponse({
                    'success': False,
                    'error': str(e)
                })
        
        # Handle regular form submission
        form = CustomerForm(request.POST)
        if form.is_valid():
            customer = form.save()
            messages.success(request, f"Customer '{customer.customer_name}' added successfully!")
            return redirect('customer_list')
    else:
        form = CustomerForm()
    
    context = {
        'form': form,
        'title': 'Add Customer'
    }
    return render(request, 'customers/customer_form.html', context)

@login_required
def update_customer(request, pk):
    customer = get_object_or_404(CustomerMaster, customerid=pk)
    
    if request.method == 'POST':
        form = CustomerForm(request.POST, instance=customer)
        if form.is_valid():
            form.save()
            messages.success(request, f"Customer '{customer.customer_name}' updated successfully!")
            return redirect('customer_list')
    else:
        form = CustomerForm(instance=customer)
    
    context = {
        'form': form,
        'customer': customer,
        'title': 'Update Customer'
    }
    return render(request, 'customers/customer_form.html', context)

@login_required
def customer_detail(request, pk):
    customer = get_object_or_404(CustomerMaster, customerid=pk)
    
    # Get invoices for this customer filtered by selected financial year
    all_invoices = SalesInvoiceMaster.objects.filter(
        customerid=pk
    ).prefetch_related('applied_return_credits').order_by('-sales_invoice_date')
    invoices = all_invoices
    invoices = apply_year_filter(invoices, request, 'sales_invoice_date')

    all_fy_groups = {}
    for invoice in all_invoices:
        financial_year = get_financial_year_label(invoice.sales_invoice_date)
        group = all_fy_groups.setdefault(financial_year, {
            'year': financial_year,
            'invoices': [],
            'total_amount': 0,
            'total_paid': 0,
            'balance': 0,
        })
        amount = invoice.sales_invoice_total
        paid = invoice.sales_invoice_paid or 0
        group['invoices'].append({
            'invoice': invoice,
            'amount': amount,
            'paid': paid,
            'balance': invoice.balance_due,
        })
        group['total_amount'] += amount
        group['total_paid'] += paid
        group['balance'] += invoice.balance_due
    
    # Calculate total sales and payment amounts
    total_sales = 0
    total_paid = 0
    
    total_sales = sum(invoice.sales_invoice_total for invoice in invoices)
    
    # Calculate total paid directly from SalesInvoiceMaster
    total_paid = invoices.aggregate(total=Sum('sales_invoice_paid'))['total'] or 0
    
    # Calculate balance
    balance = sum(invoice.balance_due for invoice in invoices)
    available_return_credit = sum(
        (amount for _, amount in customer_return_credit_balances(customer)),
        Decimal('0.00'),
    )
    available_customer_advance = customer_available_advance(customer)
    
    context = {
        'customer': customer,
        'invoices': invoices,
        'all_fy_groups': list(all_fy_groups.values()),
        'total_sales': total_sales,
        'total_paid': total_paid,
        'balance': balance,
        'available_return_credit': available_return_credit,
        'available_customer_advance': available_customer_advance,
        'title': f'Customer: {customer.customer_name}'
    }
    return render(request, 'customers/customer_detail.html', context)

@login_required
def delete_customer(request, pk):
    # Check if user is admin (case-insensitive)
    if not request.user.user_type.lower() in ['admin']:
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('customer_list')
        
    customer = get_object_or_404(CustomerMaster, customerid=pk)
    
    if request.method == 'POST':
        customer_name = customer.customer_name
        try:
            customer.delete()
            messages.success(request, f"Customer '{customer_name}' deleted successfully!")
        except Exception as e:
            messages.error(request, f"Cannot delete customer. It is referenced by other records. Error: {str(e)}")
        return redirect('customer_list')
    
    context = {
        'customer': customer,
        'title': 'Delete Customer'
    }
    return render(request, 'customers/customer_confirm_delete.html', context)

# Purchase Invoice views
@login_required
def invoice_list(request):
    invoices = InvoiceMaster.objects.prefetch_related(
        'applied_return_credits'
    ).order_by('-invoice_date')
    invoices = apply_year_filter(invoices, request, 'invoice_date')
    
    # Search functionality
    search_query = request.GET.get('search', '')
    if search_query:
        invoices = invoices.filter(
            Q(invoice_no__icontains=search_query) | 
            Q(supplierid__supplier_name__icontains=search_query)
        )
    
    # Filter by date range
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    if start_date and end_date:
        try:
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date, '%Y-%m-%d').date()
            invoices = invoices.filter(invoice_date__range=[start_date, end_date])
        except ValueError:
            messages.error(request, "Invalid date format. Please use YYYY-MM-DD.")
    
    # Pagination
    paginator = Paginator(invoices, 10)
    page_number = request.GET.get('page')
    invoices = paginator.get_page(page_number)
    
    context = {
        'invoices': invoices,
        'search_query': search_query,
        'start_date': start_date if 'start_date' in locals() else '',
        'end_date': end_date if 'end_date' in locals() else '',
        'title': 'Purchase Invoice List'
    }
    return render(request, 'purchases/invoice_list.html', context)

@login_required
def add_invoice(request):
    if request.method == 'POST':
        form = InvoiceForm(request.POST)
        if form.is_valid():
            invoice = form.save(commit=False)
            invoice.invoice_paid = 0  # Initialize paid amount to 0
            invoice.save(update_fields=['payment_status'])
            messages.success(request, f"Purchase Invoice #{invoice.invoice_no} added successfully!")
            return redirect('invoice_detail', pk=invoice.invoiceid)
    else:
        form = InvoiceForm()
    
    context = {
        'form': form,
        'title': 'Add Purchase Invoice'
    }
    return render(request, 'purchases/invoice_form.html', context)

@login_required
def edit_invoice(request, pk):
    # Only allow POST requests to prevent accidental data deletion on page refresh
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    
    invoice = get_object_or_404(InvoiceMaster, invoiceid=pk)
    
    try:
        with transaction.atomic():
            from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

            # Update invoice basic details
            invoice.invoice_no = (request.POST.get('invoice_no') or '').strip()
            if not invoice.invoice_no:
                raise ValueError('Invoice number is required.')
            invoice.invoice_date = datetime.strptime(
                request.POST.get('invoice_date'), '%Y-%m-%d'
            ).date()
            new_supplier_id = request.POST.get('supplierid')
            if not new_supplier_id or not SupplierMaster.objects.filter(
                supplierid=new_supplier_id
            ).exists():
                raise ValueError('Select a valid supplier.')
            if str(new_supplier_id) != str(invoice.supplierid_id) and (
                InvoicePaid.objects.filter(ip_invoiceid=invoice).exists()
                or ReturnCreditAdjustment.objects.filter(
                    purchase_invoice=invoice
                ).exists()
                or SupplierAdvance.objects.filter(origin_invoice=invoice).exists()
            ):
                raise ValueError(
                    'Supplier cannot be changed after payments or supplier credits have been applied.'
                )
            invoice.supplierid_id = new_supplier_id
            invoice.scroll_no = request.POST.get('scroll_no') or ''
            invoice.transport_charges = float(request.POST.get('transport_charges') or 0)
            if invoice.transport_charges < 0:
                raise ValueError('Transport charges cannot be negative.')
            
            # Process products data if provided
            products_data = request.POST.get('products_data')
            if products_data:
                try:
                    products = json.loads(products_data)
                    if not isinstance(products, list) or any(not isinstance(item, dict) for item in products):
                        raise ValueError('Invalid products data.')

                    submitted_tax = request.POST.get('total_tax')
                    if submitted_tax not in (None, ''):
                        total_tax = Decimal(submitted_tax)
                    elif invoice.total_tax is not None:
                        total_tax = Decimal(str(invoice.total_tax))
                    else:
                        total_tax = None
                    if total_tax is not None and (not total_tax.is_finite() or total_tax < 0):
                        raise ValueError('Total tax must be a valid non-negative amount.')

                    taxable_products_total = Decimal('0')
                    calculated_tax_total = Decimal('0')
                    
                    # Get existing products for this invoice
                    existing_products = list(PurchaseMaster.objects.filter(product_invoiceid=invoice))
                    
                    # Clear all existing products first
                    for purchase in existing_products:
                        purchase.delete()
                
                    # Add all products from the form (both existing and new)
                    for product_data in products:
                        try:
                            product = ProductMaster.objects.get(productid=product_data['productid'])
                            
                            # Create purchase entry
                            purchase = PurchaseMaster(
                                product_supplierid=invoice.supplierid,
                                product_invoiceid=invoice,
                                product_invoice_no=invoice.invoice_no,
                                productid=product,
                                product_name=product.product_name,
                                product_company=product.product_company,
                                product_packing=product.product_packing,
                                product_batch_no=product_data.get('batch_no', ''),
                                product_expiry=product_data.get('expiry', ''),
                                product_MRP=float(product_data.get('mrp', 0)),
                                product_purchase_rate=float(product_data.get('purchase_rate', 0)),
                                product_quantity=float(product_data.get('quantity', 0)),
                                product_free_qty=float(product_data.get('free_qty', 0)),
                                product_scheme=float(product_data.get('scheme', 0)),
                                product_discount_got=float(product_data.get('discount', 0)),
                                CGST=float(product_data.get('cgst', 0)),
                                SGST=float(product_data.get('sgst', 0)),
                                source_challan_no=(str(product_data.get('source_challan_no') or '').strip() or None),
                                purchase_calculation_mode=product_data.get('calculation_mode', 'flat'),
                                product_transportation_charges=0
                            )
                            source_challan_date = str(product_data.get('source_challan_date') or '').strip()
                            if source_challan_date:
                                purchase.source_challan_date = datetime.strptime(
                                    source_challan_date, '%Y-%m-%d'
                                ).date()
                            
                            # Store rates in PurchaseMaster (fix for rates becoming 0.00)
                            purchase.rate_a = float(product_data.get('rate_A', 0) or product_data.get('rate_a', 0) or 0)
                            purchase.rate_b = float(product_data.get('rate_B', 0) or product_data.get('rate_b', 0) or 0)
                            purchase.rate_c = float(product_data.get('rate_C', 0) or product_data.get('rate_c', 0) or 0)
                            
                            # Calculate actual rate and total with proper precision using Decimal
                            from decimal import Decimal, ROUND_HALF_UP
                            
                            base_amount = Decimal(str(purchase.product_purchase_rate)) * Decimal(str(purchase.product_quantity))
                            
                            if purchase.purchase_calculation_mode == 'flat':
                                discounted_amount = base_amount - Decimal(str(purchase.product_discount_got))
                                purchase.actual_rate_per_qty = float(discounted_amount / Decimal(str(purchase.product_quantity))) if purchase.product_quantity > 0 else 0
                            else:
                                discounted_amount = base_amount * (Decimal('1') - (Decimal(str(purchase.product_discount_got)) / Decimal('100')))
                                purchase.actual_rate_per_qty = float(discounted_amount / Decimal(str(purchase.product_quantity))) if purchase.product_quantity > 0 else 0
                            
                            purchase.product_actual_rate = purchase.actual_rate_per_qty
                            
                            # Calculate GST amounts with proper precision
                            cgst_amount = discounted_amount * (Decimal(str(purchase.CGST)) / Decimal('100'))
                            sgst_amount = discounted_amount * (Decimal(str(purchase.SGST)) / Decimal('100'))
                            taxable_products_total += discounted_amount
                            calculated_tax_total += cgst_amount + sgst_amount
                            
                            # Total amount including GST with proper rounding (fix for proper total calculation)
                            total_with_gst = discounted_amount + cgst_amount + sgst_amount
                            purchase.total_amount = float(total_with_gst.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
                            
                            purchase.save()
                            
                            # Update sale rates - always save (fix for rates becoming 0.00)
                            rate_A = float(product_data.get('rate_A', 0) or product_data.get('rate_a', 0) or 0)
                            rate_B = float(product_data.get('rate_B', 0) or product_data.get('rate_b', 0) or 0)
                            rate_C = float(product_data.get('rate_C', 0) or product_data.get('rate_c', 0) or 0)
                            
                            SaleRateMaster.objects.update_or_create(
                                productid=purchase.productid,
                                product_batch_no=purchase.product_batch_no,
                                defaults={
                                    'rate_A': rate_A,
                                    'rate_B': rate_B,
                                    'rate_C': rate_C
                                }
                            )
                                
                        except ProductMaster.DoesNotExist:
                            raise ValueError(
                                f"Product with ID {product_data.get('productid')} was not found."
                            )

                    if total_tax is None:
                        total_tax = calculated_tax_total
                    invoice.total_tax = float(total_tax)
                    products_decimal = taxable_products_total + total_tax
                    transport_decimal = Decimal(str(invoice.transport_charges or 0))

                    # Apply whole invoice discount if provided
                    whole_disc_val = Decimal(str(request.POST.get('whole_discount_amount', 0) or 0))
                    whole_disc_type = request.POST.get('whole_discount_type', 'flat')
                    if whole_disc_val > 0:
                        if whole_disc_type == 'percentage':
                            whole_disc_amt = (products_decimal * whole_disc_val / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        else:
                            whole_disc_amt = min(whole_disc_val, products_decimal)
                    else:
                        whole_disc_amt = Decimal('0')

                    total_decimal = products_decimal + transport_decimal - whole_disc_amt
                    invoice.invoice_total = float(total_decimal.quantize(Decimal('1'), rounding=ROUND_HALF_UP))
                    invoice.whole_discount_amount = float(whole_disc_amt)

                    initial_payment_mode = (
                        request.POST.get('initial_payment_mode') or ''
                    ).strip().lower()
                    apply_return_credit = (
                        request.POST.get('apply_return_credit') == 'on'
                    )
                    apply_supplier_advance = (
                        request.POST.get('apply_supplier_advance') == 'on'
                    )
                    invoice.save()
                    _apply_invoice_edit_settlements(
                        invoice,
                        initial_payment_mode,
                        apply_return_credit=apply_return_credit,
                        apply_supplier_advance=apply_supplier_advance,
                    )
                    
                except (json.JSONDecodeError, InvalidOperation, TypeError) as exc:
                    raise ValueError(f'Invalid invoice product or tax data: {exc}') from exc
        
        if float(invoice.invoice_total or 0) + 0.01 < (
            float(invoice.invoice_paid or 0) + float(invoice.return_credit_adjusted or 0)
        ):
            return JsonResponse({
                'success': False,
                'error': 'Invoice total cannot be less than the amount already paid and return credit applied.'
            }, status=400)

        invoice.save()
        invoice_balance = invoice.balance_due
        if invoice_balance <= 0.01:
            invoice.payment_status = 'paid'
        elif invoice.invoice_paid > 0 or invoice.return_credit_adjusted > 0:
            invoice.payment_status = 'partial'
        else:
            invoice.payment_status = 'pending'
        invoice.save(update_fields=['payment_status'])
        
        messages.success(request, f'Invoice #{invoice.invoice_no} updated successfully!')
        
        return JsonResponse({
            'success': True,
            'message': f'Invoice #{invoice.invoice_no} updated successfully!'
        })
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e)
        })

@login_required
def invoice_detail(request, pk):
    invoice = get_object_or_404(InvoiceMaster, invoiceid=pk)
    
    # Get all purchases under this invoice
    purchases = PurchaseMaster.objects.filter(product_invoiceid=pk).select_related('productid')
    
    # Add batch-specific rates to each purchase - fetch from PurchaseMaster first, then SaleRateMaster
    for purchase in purchases:
        if purchase.rate_a or purchase.rate_b or purchase.rate_c:
            purchase.rate_A = purchase.rate_a
            purchase.rate_B = purchase.rate_b
            purchase.rate_C = purchase.rate_c
        else:
            try:
                batch_rate = SaleRateMaster.objects.get(
                    productid=purchase.productid,
                    product_batch_no=purchase.product_batch_no
                )
                purchase.rate_A = batch_rate.rate_A
                purchase.rate_B = batch_rate.rate_B
                purchase.rate_C = batch_rate.rate_C
            except SaleRateMaster.DoesNotExist:
                purchase.rate_A = 0
                purchase.rate_B = 0
                purchase.rate_C = 0
    
    # Calculate the sum of all purchase entries
    purchases_total = purchases.aggregate(Sum('total_amount'))['total_amount__sum'] or 0

    taxable_products_total = Decimal('0')
    calculated_tax_total = Decimal('0')
    for purchase in purchases:
        base_amount = Decimal(str(purchase.product_purchase_rate)) * Decimal(str(purchase.product_quantity))
        discount = Decimal(str(purchase.product_discount_got or 0))
        discount_amount = (
            base_amount * discount / Decimal('100')
            if purchase.purchase_calculation_mode == 'percentage'
            else discount
        )
        taxable_amount = base_amount - discount_amount
        taxable_products_total += taxable_amount
        calculated_tax_total += taxable_amount * (
            Decimal(str(purchase.CGST or 0)) + Decimal(str(purchase.SGST or 0))
        ) / Decimal('100')

    edit_total_tax = (
        Decimal(str(invoice.total_tax))
        if invoice.total_tax is not None
        else calculated_tax_total
    )
    calculated_discount = max(
        Decimal('0'),
        taxable_products_total
        + edit_total_tax
        + Decimal(str(invoice.transport_charges or 0))
        - Decimal(str(invoice.invoice_total or 0)),
    )
    edit_whole_discount = (
        Decimal(str(invoice.whole_discount_amount))
        if invoice.whole_discount_amount
        else calculated_discount
    )
    
    # Calculate the difference between invoice total and sum of purchases
    # Whole invoice discount is already baked into invoice.invoice_total,
    # so compare invoice_total directly against purchases_total + transport.
    # A negative difference means whole discount was applied — not a pending entry.
    purchases_total_with_transport = (
        purchases_total
        + (invoice.transport_charges or 0)
        + float(edit_total_tax - calculated_tax_total)
    )
    invoice_pending = invoice.invoice_total - purchases_total_with_transport
    
    # Only flag as pending if products EXCEED invoice total (data entry error),
    # not when invoice_total < purchases+transport (that's whole discount).
    has_pending_entries = invoice_pending > 0.01
    payments = InvoicePaid.objects.filter(ip_invoiceid=pk).order_by('-payment_date')
    edit_initial_cash_amount = InvoicePaid.objects.filter(
        ip_invoiceid=invoice,
        payment_mode__iexact='cash',
        payment_ref_no='',
    ).aggregate(total=Sum('payment_amount'))['total'] or 0
    edit_supplier_advance_applied = InvoicePaid.objects.filter(
        ip_invoiceid=invoice,
        payment_mode__iexact='Supplier Advance',
    ).aggregate(total=Sum('payment_amount'))['total'] or 0
    return_credit_adjustments = invoice.applied_return_credits.select_related(
        'return_invoice'
    ).order_by('adjustment_date', 'id')
    settled_amount = invoice.invoice_paid + invoice.return_credit_adjusted
    settled_percent = (
        min(100, settled_amount / invoice.invoice_total * 100)
        if invoice.invoice_total > 0 else 0
    )
    
    # Get challan products for this supplier (if any exist)
    from .models import SupplierChallanMaster
    challan_products = SupplierChallanMaster.objects.filter(
        product_suppliername=invoice.supplierid
    ).select_related('product_id').order_by('-challan_entry_date')
    
    # Get suppliers and products for modal
    suppliers = SupplierMaster.objects.all().order_by('supplier_name')
    products = ProductMaster.objects.all().order_by('product_name')
    
    context = {
        'invoice': invoice,
        'purchases': purchases,
        'payments': payments,
        'edit_initial_cash_amount': edit_initial_cash_amount,
        'edit_supplier_advance_applied': edit_supplier_advance_applied,
        'return_credit_adjustments': return_credit_adjustments,
        'settled_percent': settled_percent,
        'purchases_total': purchases_total,
        'edit_total_tax': float(edit_total_tax),
        'edit_total_tax_is_manual': abs(edit_total_tax - calculated_tax_total) > Decimal('0.005'),
        'edit_whole_discount': float(edit_whole_discount),
        'invoice_pending': invoice_pending,
        'has_pending_entries': invoice_pending > 0.01,  # Only show when products are MISSING (positive gap), not when whole discount applied (negative gap)
        'challan_products': challan_products,
        'suppliers': suppliers,
        'products': products,
        'title': f'Purchase Invoice #{invoice.invoice_no}'
    }
    return render(request, 'purchases/invoice_detail.html', context)

@login_required
def add_purchase(request, invoice_id):
    invoice = get_object_or_404(InvoiceMaster, invoiceid=invoice_id)
    
    if request.method == 'POST':
        form = PurchaseForm(request.POST)
        if form.is_valid():
            purchase = form.save(commit=False)
            
            # Set additional fields
            purchase.product_supplierid = invoice.supplierid
            purchase.product_invoiceid = invoice
            purchase.product_invoice_no = invoice.invoice_no
            
            # Get product details from the selected product
            product = purchase.productid
            purchase.product_name = product.product_name
            purchase.product_company = product.product_company
            purchase.product_packing = product.product_packing
            
            # Calculate actual rate based on discount and quantity
            if purchase.purchase_calculation_mode == 'flat':
                # Flat discount amount
                purchase.actual_rate_per_qty = purchase.product_purchase_rate - (purchase.product_discount_got / purchase.product_quantity)
            else:
                # Percentage discount
                purchase.actual_rate_per_qty = purchase.product_purchase_rate * (1 - (purchase.product_discount_got / 100))
            
            purchase.product_actual_rate = purchase.actual_rate_per_qty
            
            # Calculate total amount before transport charges
            purchase.total_amount = round(purchase.product_actual_rate * purchase.product_quantity, 2)
            
            # Check if adding this product would exceed the invoice total
            existing_purchases_total = PurchaseMaster.objects.filter(
                product_invoiceid=invoice
            ).aggregate(total=Sum('total_amount'))['total'] or 0
            
            new_total = existing_purchases_total + purchase.total_amount
            
            if new_total > invoice.invoice_total:
                messages.error(
                    request, 
                    f"Adding this product would exceed the invoice total amount of ₹{invoice.invoice_total}. "
                    f"Current total: ₹{existing_purchases_total:.2f}, This product: ₹{purchase.total_amount:.2f}, "
                    f"New total would be: ₹{new_total:.2f}"
                )
                context = {
                    'form': form,
                    'invoice': invoice,
                    'title': 'Add Purchase'
                }
                return render(request, 'purchases/purchase_form.html', context)
            
            # Calculate and distribute transport charges
            if invoice.transport_charges > 0:
                # Count existing products plus this new one
                existing_purchases = list(PurchaseMaster.objects.filter(product_invoiceid=invoice))
                total_products = len(existing_purchases) + 1
                
                # Calculate transport share per product
                transport_share_per_product = round(invoice.transport_charges / total_products, 2)
                
                # Update this product's transport charges
                purchase.product_transportation_charges = transport_share_per_product
                
                # Add the transport share to the actual rate
                transport_per_unit = round(transport_share_per_product / purchase.product_quantity, 2)
                purchase.product_actual_rate = round(purchase.actual_rate_per_qty + transport_per_unit, 2)
                
                # Recalculate total amount with transport charges included
                purchase.total_amount = round(purchase.product_actual_rate * purchase.product_quantity, 2)
                
                # Update existing products to redistribute transport charges
                for prev_purchase in existing_purchases:
                    prev_purchase.product_transportation_charges = transport_share_per_product
                    transport_per_unit = transport_share_per_product / prev_purchase.product_quantity
                    prev_purchase.product_actual_rate = prev_purchase.actual_rate_per_qty + transport_per_unit
                    prev_purchase.total_amount = prev_purchase.product_actual_rate * prev_purchase.product_quantity
                    prev_purchase.save()
            else:
                purchase.product_transportation_charges = 0
            
            purchase.save()
            
            # Save batch-specific sale rates to SaleRateMaster
            rate_A = form.cleaned_data.get('rate_A')
            rate_B = form.cleaned_data.get('rate_B')
            rate_C = form.cleaned_data.get('rate_C')
            
            # Check if any of the rates were specified
            if rate_A is not None or rate_B is not None or rate_C is not None:
                
                # Check if a rate entry already exists for this product batch
                try:
                    batch_rate = SaleRateMaster.objects.get(
                        productid=product,
                        product_batch_no=purchase.product_batch_no
                    )
                    # Update existing entry
                    batch_rate.rate_A = rate_A
                    batch_rate.rate_B = rate_B
                    batch_rate.rate_C = rate_C
                    batch_rate.save()
                except SaleRateMaster.DoesNotExist:
                    # Create new entry
                    SaleRateMaster.objects.create(
                        productid=product,
                        product_batch_no=purchase.product_batch_no,
                        rate_A=rate_A,
                        rate_B=rate_B,
                        rate_C=rate_C
                    )
            
            messages.success(request, f"Purchase for {purchase.product_name} added successfully!")
            return redirect('invoice_detail', pk=invoice_id)
    else:
        form = PurchaseForm()
    
    context = {
        'form': form,
        'invoice': invoice,
        'title': 'Add Purchase'
    }
    return render(request, 'purchases/purchase_form.html', context)

@login_required
def edit_purchase(request, invoice_id, purchase_id):
    invoice = get_object_or_404(InvoiceMaster, invoiceid=invoice_id)
    purchase = get_object_or_404(PurchaseMaster, purchaseid=purchase_id)
    
    # Ensure this purchase belongs to the specified invoice
    if purchase.product_invoiceid.invoiceid != invoice.invoiceid:
        messages.error(request, "This purchase does not belong to the specified invoice.")
        return redirect('invoice_detail', pk=invoice_id)
    
    if request.method == 'POST':
        form = PurchaseForm(request.POST, instance=purchase)
        if form.is_valid():
            purchase = form.save(commit=False)
            
            # Get product details from the selected product
            product = purchase.productid
            purchase.product_name = product.product_name
            purchase.product_company = product.product_company
            purchase.product_packing = product.product_packing
            
            # Store old quantity for comparison
            old_purchase = PurchaseMaster.objects.get(purchaseid=purchase_id)
            old_total = old_purchase.total_amount
            
            # Calculate actual rate based on discount and quantity
            if purchase.purchase_calculation_mode == 'flat':
                # Flat discount amount
                purchase.actual_rate_per_qty = round(purchase.product_purchase_rate - (purchase.product_discount_got / purchase.product_quantity), 2)
            else:
                # Percentage discount
                purchase.actual_rate_per_qty = round(purchase.product_purchase_rate * (1 - (purchase.product_discount_got / 100)), 2)
            
            purchase.product_actual_rate = purchase.actual_rate_per_qty
            
            # Calculate total amount without transport charges
            base_total = round(purchase.product_actual_rate * purchase.product_quantity, 2)
            
            # Check if updating this product would exceed the invoice total
            # Get the sum of all purchases for this invoice excluding the current one
            other_purchases_total = PurchaseMaster.objects.filter(
                product_invoiceid=invoice
            ).exclude(
                purchaseid=purchase_id
            ).aggregate(total=Sum('total_amount'))['total'] or 0
            
            new_total = other_purchases_total + base_total
            
            if new_total > invoice.invoice_total:
                messages.error(
                    request, 
                    f"Updating this product would exceed the invoice total amount of ₹{invoice.invoice_total}. "
                    f"Other products total: ₹{other_purchases_total:.2f}, This product: ₹{base_total:.2f}, "
                    f"New total would be: ₹{new_total:.2f}"
                )
                # Restore form with current values
                try:
                    batch_rate = SaleRateMaster.objects.get(
                        productid=old_purchase.productid,
                        product_batch_no=old_purchase.product_batch_no
                    )
                    form = PurchaseForm(instance=old_purchase, initial={
                        'rate_A': batch_rate.rate_A,
                        'rate_B': batch_rate.rate_B,
                        'rate_C': batch_rate.rate_C
                    })
                except SaleRateMaster.DoesNotExist:
                    form = PurchaseForm(instance=old_purchase)
                
                context = {
                    'form': form,
                    'invoice': invoice,
                    'purchase': old_purchase,
                    'title': 'Edit Purchase',
                    'is_edit': True
                }
                return render(request, 'purchases/purchase_form.html', context)
            
            # Calculate and distribute transport charges
            if invoice.transport_charges > 0:
                # Get all purchases for this invoice excluding the current one
                other_purchases = list(PurchaseMaster.objects.filter(
                    product_invoiceid=invoice
                ).exclude(
                    purchaseid=purchase_id
                ))
                
                total_products = len(other_purchases) + 1
                
                # Calculate transport share per product
                transport_share_per_product = round(invoice.transport_charges / total_products, 2)
                
                # Update this product's transport charges
                purchase.product_transportation_charges = transport_share_per_product
                
                # Add transport share to actual rate
                transport_per_unit = round(transport_share_per_product / purchase.product_quantity, 2)
                purchase.product_actual_rate = round(purchase.actual_rate_per_qty + transport_per_unit, 2)
                
                # Recalculate total amount with transport charges included
                purchase.total_amount = round(purchase.product_actual_rate * purchase.product_quantity, 2)
                
                # Update other products to redistribute transport charges
                for other_purchase in other_purchases:
                    other_purchase.product_transportation_charges = transport_share_per_product
                    other_transport_per_unit = round(transport_share_per_product / other_purchase.product_quantity, 2)
                    other_purchase.product_actual_rate = round(other_purchase.actual_rate_per_qty + other_transport_per_unit, 2)
                    other_purchase.total_amount = round(other_purchase.product_actual_rate * other_purchase.product_quantity, 2)
                    other_purchase.save()
            else:
                purchase.product_transportation_charges = 0
                purchase.total_amount = base_total
            
            purchase.save()
            
            # Only recalculate invoice total if quantity or rate changed, not for expiry date changes
            # Check if this is just an expiry date change
            old_purchase_data = PurchaseMaster.objects.get(purchaseid=purchase_id)
            is_expiry_only_change = (
                old_purchase_data.product_quantity == purchase.product_quantity and
                old_purchase_data.product_purchase_rate == purchase.product_purchase_rate and
                old_purchase_data.product_discount_got == purchase.product_discount_got and
                old_purchase_data.product_expiry != purchase.product_expiry
            )
            
            # Only update invoice total if it's not just an expiry date change
            if not is_expiry_only_change:
                all_purchases = PurchaseMaster.objects.filter(product_invoiceid=invoice)
                new_invoice_total = sum(p.total_amount for p in all_purchases)
                invoice.invoice_total = new_invoice_total
                invoice.save()
            
            # Save batch-specific sale rates to both PurchaseMaster and SaleRateMaster
            rate_A = form.cleaned_data.get('rate_A') or 0.0
            rate_B = form.cleaned_data.get('rate_B') or 0.0
            rate_C = form.cleaned_data.get('rate_C') or 0.0
            
            # Store rates in PurchaseMaster
            purchase.rate_a = rate_A
            purchase.rate_b = rate_B
            purchase.rate_c = rate_C
            purchase.save()
            
            # Also update SaleRateMaster
            try:
                batch_rate = SaleRateMaster.objects.get(
                    productid=product,
                    product_batch_no=purchase.product_batch_no
                )
                batch_rate.rate_A = rate_A
                batch_rate.rate_B = rate_B
                batch_rate.rate_C = rate_C
                batch_rate.save()
            except SaleRateMaster.DoesNotExist:
                SaleRateMaster.objects.create(
                    productid=product,
                    product_batch_no=purchase.product_batch_no,
                    rate_A=rate_A,
                    rate_B=rate_B,
                    rate_C=rate_C
                )
            
            messages.success(request, f"Purchase for {purchase.product_name} updated successfully!")
            return redirect('invoice_detail', pk=invoice_id)
    else:
        # Try to get current rates - first from PurchaseMaster, then from SaleRateMaster
        rate_A = purchase.rate_a if purchase.rate_a else 0.0
        rate_B = purchase.rate_b if purchase.rate_b else 0.0
        rate_C = purchase.rate_c if purchase.rate_c else 0.0
        
        if not (rate_A or rate_B or rate_C):
            try:
                batch_rate = SaleRateMaster.objects.get(
                    productid=purchase.productid,
                    product_batch_no=purchase.product_batch_no
                )
                rate_A = batch_rate.rate_A
                rate_B = batch_rate.rate_B
                rate_C = batch_rate.rate_C
            except SaleRateMaster.DoesNotExist:
                pass
        
        # Initialize the form with current values including rates
        form = PurchaseForm(instance=purchase, initial={
            'rate_A': rate_A,
            'rate_B': rate_B,
            'rate_C': rate_C
        })
    
    context = {
        'form': form,
        'invoice': invoice,
        'purchase': purchase,
        'title': 'Edit Purchase',
        'is_edit': True
    }
    return render(request, 'purchases/purchase_form.html', context)

@login_required
def delete_purchase(request, invoice_id, purchase_id):
    invoice = get_object_or_404(InvoiceMaster, invoiceid=invoice_id)
    purchase = get_object_or_404(PurchaseMaster, purchaseid=purchase_id)
    
    # Ensure this purchase belongs to the specified invoice
    if purchase.product_invoiceid.invoiceid != invoice.invoiceid:
        messages.error(request, "This purchase does not belong to the specified invoice.")
        return redirect('invoice_detail', pk=invoice_id)
    
    # Check if user is admin (case-insensitive)
    if not request.user.user_type.lower() in ['admin']:
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('invoice_detail', pk=invoice_id)
    
    if request.method == 'POST':
        product_name = purchase.product_name
        try:
            # Before deleting, check if we need to redistribute transport charges
            if invoice.transport_charges > 0:
                # Get all other purchases for this invoice
                other_purchases = list(PurchaseMaster.objects.filter(
                    product_invoiceid=invoice
                ).exclude(
                    purchaseid=purchase_id
                ))
                
                # If there are other purchases, redistribute transport charges
                if other_purchases:
                    # Calculate new transport share per product
                    transport_share_per_product = invoice.transport_charges / len(other_purchases)
                    
                    # Update all other products with new transport charges
                    for other_purchase in other_purchases:
                        other_purchase.product_transportation_charges = transport_share_per_product
                        transport_per_unit = transport_share_per_product / other_purchase.product_quantity
                        other_purchase.product_actual_rate = other_purchase.actual_rate_per_qty + transport_per_unit
                        other_purchase.total_amount = other_purchase.product_actual_rate * other_purchase.product_quantity
                        other_purchase.save()
            
            # Now delete the purchase
            purchase.delete()
            
            # Recalculate and update invoice total
            remaining_purchases = PurchaseMaster.objects.filter(product_invoiceid=invoice)
            new_total = sum(p.total_amount for p in remaining_purchases)
            invoice.invoice_total = new_total
            invoice.save()
            
            messages.success(request, f"Purchase for {product_name} deleted successfully! Invoice total updated to ₹{new_total:.2f}")
        except Exception as e:
            messages.error(request, f"Cannot delete purchase. Error: {str(e)}")
        return redirect('invoice_detail', pk=invoice_id)
    
    context = {
        'invoice': invoice,
        'purchase': purchase,
        'title': 'Delete Purchase'
    }
    return render(request, 'purchases/purchase_confirm_delete.html', context)

@login_required
def add_invoice_payment(request, invoice_id):
    invoice = get_object_or_404(InvoiceMaster, invoiceid=invoice_id)
    
    if request.method == 'POST':
        # Handle AJAX request
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            try:
                # Validate required fields
                payment_date = request.POST.get('payment_date')
                payment_amount_str = request.POST.get('payment_amount')
                payment_mode = request.POST.get('payment_mode')
                payment_ref_no = request.POST.get('payment_ref_no', '')
                
                if not payment_date:
                    return JsonResponse({
                        'success': False,
                        'error': 'Payment date is required'
                    })
                
                if not payment_amount_str:
                    return JsonResponse({
                        'success': False,
                        'error': 'Payment amount is required'
                    })
                
                if not payment_mode:
                    return JsonResponse({
                        'success': False,
                        'error': 'Payment mode is required'
                    })
                
                try:
                    payment_amount = float(payment_amount_str)
                except (ValueError, TypeError):
                    return JsonResponse({
                        'success': False,
                        'error': 'Invalid payment amount'
                    })
                
                if payment_amount <= 0:
                    return JsonResponse({
                        'success': False,
                        'error': 'Payment amount must be greater than 0'
                    })
                
                # Parse date
                from datetime import datetime
                try:
                    parsed_date = datetime.strptime(payment_date, '%Y-%m-%d').date()
                except ValueError:
                    return JsonResponse({
                        'success': False,
                        'error': 'Invalid date format'
                    })
                
                # Create payment record
                from .models import InvoicePaid, SupplierAdvance, AdvanceLedger
                from decimal import Decimal, ROUND_HALF_UP
                from django.db import transaction as db_transaction

                with db_transaction.atomic():
                    supplier = invoice.supplierid
                    inv_total = Decimal(str(invoice.invoice_total or 0))
                    inv_paid = Decimal(str(invoice.invoice_paid or 0))
                    inv_balance = Decimal(str(invoice.balance_due)).quantize(
                        Decimal('0.01'), rounding=ROUND_HALF_UP
                    )
                    pay_amount = Decimal(str(payment_amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    advance_used = Decimal('0')

                    # Step 1: Use existing advance balance first
                    advance_qs = list(SupplierAdvance.objects.filter(supplier=supplier, amount__gt=0).order_by('payment_date'))
                    for adv in advance_qs:
                        if inv_balance <= 0:
                            break
                        adv_amount = Decimal(str(adv.amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        apply_adv = min(adv_amount, inv_balance)
                        payment = InvoicePaid.objects.create(
                            ip_invoiceid=invoice,
                            payment_date=parsed_date,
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
                            entry_date=parsed_date,
                            invoice_ref=invoice.invoice_no,
                            narration=f'Advance adjusted against Invoice {invoice.invoice_no}',
                            supplier_advance=adv,
                            invoice_payment=payment,
                        )
                        inv_balance -= apply_adv
                        inv_paid += apply_adv
                        adv.amount = float(adv_amount - apply_adv)
                        adv.save()
                        advance_used += apply_adv

                    # Step 2: Apply new cash payment to remaining balance
                    if inv_balance > 0 and pay_amount > 0:
                        apply_cash = min(pay_amount, inv_balance)
                        InvoicePaid.objects.create(
                            ip_invoiceid=invoice,
                            payment_date=parsed_date,
                            payment_amount=float(apply_cash),
                            payment_mode=payment_mode,
                            payment_ref_no=payment_ref_no
                        )
                        inv_paid += apply_cash
                        inv_balance -= apply_cash
                        remaining = pay_amount - apply_cash
                    else:
                        remaining = pay_amount if inv_balance <= 0 else Decimal('0')

                    # Step 3: Save over-payment as advance
                    if remaining > 0:
                        advance = SupplierAdvance.objects.create(
                            supplier=supplier,
                            origin_invoice=invoice,
                            amount=float(remaining),
                            payment_date=parsed_date,
                            payment_mode=payment_mode,
                            reference_no=payment_ref_no,
                            narration=f'Advance from over-payment of Rs.{pay_amount}'
                        )
                        AdvanceLedger.objects.create(
                            party_type='supplier',
                            supplier=supplier,
                            entry_type='advance_in',
                            amount=float(remaining),
                            entry_date=parsed_date,
                            narration=f'Advance received Rs.{remaining} (over-payment)',
                            supplier_advance=advance,
                        )

                    # Update invoice
                    invoice.invoice_paid = float(inv_paid)
                    balance_rounded = round(float(inv_balance))
                    if balance_rounded <= 0:
                        invoice.payment_status = 'paid'
                    elif float(inv_paid) > 0:
                        invoice.payment_status = 'partial'
                    else:
                        invoice.payment_status = 'pending'
                    invoice.save()
                    invoice.refresh_from_db()

                adv_msg = f' (Rs.{advance_used} from advance)' if advance_used > 0 else ''
                return JsonResponse({
                    'success': True,
                    'message': f'Payment of Rs.{payment_amount:.2f} added successfully!{adv_msg}',
                    'new_balance': float(invoice.balance_due),
                    'new_paid_amount': float(invoice.invoice_paid),
                    'payment_status': invoice.payment_status,
                    'invoice_total': float(invoice.invoice_total)
                })
                
            except Exception as e:
                import traceback
                print(f"Payment error: {str(e)}")
                print(traceback.format_exc())
                return JsonResponse({
                    'success': False,
                    'error': f'Server error: {str(e)}'
                })
        
        # Handle regular form submission
        form = InvoicePaymentForm(request.POST)
        if form.is_valid():
            payment = form.save(commit=False)
            if payment.payment_amount > invoice.balance_due:
                messages.error(request, 'Payment amount cannot exceed the invoice balance after return-credit adjustments.')
                return redirect('add_invoice_payment', invoice_id=invoice_id)
            payment.ip_invoiceid = invoice
            
            payment.save()
            
            # Update invoice paid amount
            invoice.refresh_from_db()
            
            messages.success(request, f"Payment of {payment.payment_amount} added successfully!")
            return redirect('invoice_detail', pk=invoice_id)
    else:
        # Initialize form with current datetime
        from django.utils import timezone
        initial_data = {
            'payment_date': timezone.now().date()
        }
        form = InvoicePaymentForm(initial=initial_data)
    
    context = {
        'form': form,
        'invoice': invoice,
        'balance': invoice.balance_due,
        'title': 'Add Invoice Payment'
    }
    return render(request, 'purchases/payment_form.html', context)

@login_required
def edit_invoice_payment(request, invoice_id, payment_id):
    invoice = get_object_or_404(InvoiceMaster, invoiceid=invoice_id)
    payment = get_object_or_404(InvoicePaid, payment_id=payment_id, ip_invoiceid=invoice_id)
    return_to_history = request.POST.get('return_to') == 'advance_history'
    
    # Store original payment amount to calculate difference
    original_amount = payment.payment_amount
    
    if request.method == 'POST':
        form = InvoicePaymentForm(request.POST, instance=payment)
        if form.is_valid():
            # Calculate the difference between new and old payment amount
            new_payment = form.save(commit=False)
            difference = new_payment.payment_amount - original_amount

            if new_payment.payment_amount > invoice.balance_due + original_amount:
                messages.error(request, "Payment amount cannot exceed the invoice balance after return-credit adjustments.")
                if return_to_history:
                    return redirect('supplier_adv')
                return redirect('edit_invoice_payment', invoice_id=invoice_id, payment_id=payment_id)

            if payment.supplier_advance_id:
                advance = payment.supplier_advance
                if new_payment.payment_mode != 'Supplier Advance':
                    messages.error(request, "Advance-funded payments must remain linked to their supplier advance.")
                    if return_to_history:
                        return redirect('supplier_adv')
                    return redirect('edit_invoice_payment', invoice_id=invoice_id, payment_id=payment_id)
                if difference > advance.amount:
                    messages.error(request, "The supplier advance does not have enough balance for this payment change.")
                    if return_to_history:
                        return redirect('supplier_adv')
                    return redirect('edit_invoice_payment', invoice_id=invoice_id, payment_id=payment_id)
                new_payment.supplier_advance = advance

            with transaction.atomic():
                if payment.supplier_advance_id:
                    advance.amount = float(advance.amount - difference)
                    advance.save(update_fields=['amount'])
                new_payment.save()
                if payment.supplier_advance_id:
                    payment.advance_ledger_entries.update(
                        amount=new_payment.payment_amount,
                        entry_date=new_payment.payment_date,
                    )
            
            # Update invoice paid amount and payment status
            invoice.refresh_from_db()
            
            messages.success(request, f"Payment updated successfully!")
            if return_to_history:
                return redirect('supplier_adv')
            return redirect('invoice_detail', pk=invoice_id)
    else:
        form = InvoicePaymentForm(instance=payment)

    if return_to_history and request.method == 'POST' and not form.is_valid():
        messages.error(request, form.errors.as_text())
        return redirect('supplier_adv')
    
    context = {
        'form': form,
        'invoice': invoice,
        'payment': payment,
        'balance': invoice.balance_due + payment.payment_amount,
        'is_edit': True,
        'title': 'Edit Invoice Payment'
    }
    return render(request, 'purchases/payment_form.html', context)

@login_required
def delete_invoice_payment(request, invoice_id, payment_id):
    invoice = get_object_or_404(InvoiceMaster, invoiceid=invoice_id)
    payment = get_object_or_404(InvoicePaid, payment_id=payment_id, ip_invoiceid=invoice_id)
    
    if request.method == 'POST':
        with transaction.atomic():
            if payment.payment_mode and payment.payment_mode.lower() == 'supplier advance':
                _restore_supplier_advance_payment(payment)
                if not payment.advance_ledger_entries.exists():
                    legacy_entry = AdvanceLedger.objects.filter(
                        party_type='supplier',
                        supplier=invoice.supplierid,
                        entry_type='adjusted',
                        invoice_ref=invoice.invoice_no,
                        amount=payment.payment_amount,
                        entry_date=payment.payment_date,
                        invoice_payment__isnull=True,
                    ).first()
                    if legacy_entry:
                        legacy_entry.delete()
            payment.delete()
        
        # Recalculate invoice_paid from remaining payments
        from django.db.models import Sum
        remaining_payments = InvoicePaid.objects.filter(ip_invoiceid=invoice)
        total_paid = remaining_payments.aggregate(Sum('payment_amount'))['payment_amount__sum'] or 0
        invoice.invoice_paid = total_paid
        
        # Update payment status based on balance
        balance = invoice.balance_due
        if balance <= 0.01:
            invoice.payment_status = 'paid'
        elif invoice.invoice_paid > 0:
            invoice.payment_status = 'partial'
        else:
            invoice.payment_status = 'pending'
        
        invoice.save()
        
        messages.success(request, "Payment deleted successfully!")
        return redirect('invoice_detail', pk=invoice_id)
    
    context = {
        'payment': payment,
        'invoice': invoice,
        'title': 'Delete Invoice Payment'
    }
    return render(request, 'purchases/payment_confirm_delete.html', context)

@login_required
def delete_invoice(request, pk):
    # Check if user is admin (case-insensitive)
    if not request.user.user_type.lower() in ['admin']:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': "You don't have permission to perform this action."})
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('invoice_list')
        
    invoice = get_object_or_404(InvoiceMaster, invoiceid=pk)
    
    if request.method == 'POST':
        try:
            from .models import SupplierChallanMaster, SupplierChallanMaster2
            invoice_no = invoice.invoice_no

            if SupplierAdvance.objects.filter(
                origin_invoice=invoice,
                applications__isnull=False,
            ).exclude(applications__ip_invoiceid=invoice).exists():
                raise ValueError(
                    "This invoice's advance has already been applied to another invoice. "
                    "Remove those applications first."
                )
            
            # Move challan entries back from SupplierChallanMaster2 to SupplierChallanMaster
            purchases = PurchaseMaster.objects.filter(product_invoiceid=invoice)
            moved_back = 0
            for purchase in purchases:
                if purchase.source_challan_no:
                    challan_entries = SupplierChallanMaster2.objects.filter(
                        product_challan_no=purchase.source_challan_no,
                        product_id=purchase.productid,
                        product_batch_no=purchase.product_batch_no
                    )
                    for entry in challan_entries:
                        SupplierChallanMaster.objects.create(
                            product_suppliername=entry.product_suppliername,
                            product_challan_id=entry.product_challan_id,
                            product_challan_no=entry.product_challan_no,
                            product_id=entry.product_id,
                            product_name=entry.product_name,
                            product_company=entry.product_company,
                            product_packing=entry.product_packing,
                            product_batch_no=entry.product_batch_no,
                            product_expiry=entry.product_expiry,
                            product_mrp=entry.product_mrp,
                            product_purchase_rate=entry.product_purchase_rate,
                            product_quantity=entry.product_quantity,
                            product_free_qty=entry.product_free_qty,
                            product_scheme=entry.product_scheme,
                            product_discount=entry.product_discount,
                            product_transportation_charges=entry.product_transportation_charges,
                            actual_rate_per_qty=entry.actual_rate_per_qty,
                            product_actual_rate=entry.product_actual_rate,
                            total_amount=entry.total_amount,
                            challan_entry_date=entry.challan_entry_date,
                            cgst=entry.cgst,
                            sgst=entry.sgst,
                            challan_calculation_mode=entry.challan_calculation_mode,
                            rate_a=entry.rate_a,
                            rate_b=entry.rate_b,
                            rate_c=entry.rate_c
                        )
                        entry.delete()
                        moved_back += 1
            
            with transaction.atomic():
                _restore_advance_payments_before_invoice_delete(invoice)
                invoice.delete()
            
            # Handle AJAX request
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': True, 
                    'message': f"Purchase Invoice #{invoice_no} deleted successfully!"
                })
            
            msg = f"Purchase Invoice #{invoice_no} deleted successfully!"
            if moved_back > 0:
                msg += f" {moved_back} challan entries restored."
            messages.success(request, msg)
        except Exception as e:
            # Handle AJAX request
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': False, 
                    'error': f"Cannot delete invoice. Error: {str(e)}"
                })
            
            messages.error(request, f"Cannot delete invoice. Error: {str(e)}")
        return redirect('invoice_list')
    
    context = {
        'invoice': invoice,
        'title': 'Delete Purchase Invoice'
    }
    return render(request, 'purchases/invoice_confirm_delete.html', context)

# Sales Invoice views
@login_required
def sales_invoice_list(request):
    invoices = SalesInvoiceMaster.objects.all().order_by('-sales_invoice_date', '-sales_invoice_no')
    invoices = apply_year_filter(invoices, request, 'sales_invoice_date')
    
    # Search functionality
    search_query = request.GET.get('search', '')
    if search_query:
        invoices = invoices.filter(
            Q(sales_invoice_no__icontains=search_query) | 
            Q(customerid__customer_name__icontains=search_query)
        )
    
    # Filter by date range
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    if start_date and end_date:
        try:
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date, '%Y-%m-%d').date()
            invoices = invoices.filter(sales_invoice_date__range=[start_date, end_date])
        except ValueError:
            messages.error(request, "Invalid date format. Please use YYYY-MM-DD.")
    
    # Pagination
    paginator = Paginator(invoices, 15)
    page_number = request.GET.get('page')
    invoices = paginator.get_page(page_number)
    
    context = {
        'invoices': invoices,
        'search_query': search_query,
        'start_date': start_date if 'start_date' in locals() else '',
        'end_date': end_date if 'end_date' in locals() else '',
        'title': 'Sales Invoice List'
    }
    return render(request, 'sales/sales_invoice_list.html', context)

@login_required
def add_sales_invoice(request):
    # Generate the preview invoice number in ABC format
    preview_invoice_no = generate_sales_invoice_number()
    
    if request.method == 'POST':
        form = SalesInvoiceForm(request.POST)
        if form.is_valid():
            invoice = form.save(commit=False)
            
            # Set the generated invoice number
            invoice.sales_invoice_no = preview_invoice_no
            
            # Initialize paid amount to 0
            invoice.sales_invoice_paid = 0
            
            # Note: We don't need to set sales_invoice_total anymore as it's now calculated dynamically from sales items
            
            invoice.save()
            messages.success(request, f"Sales Invoice #{invoice.sales_invoice_no} added successfully!")
            return redirect('sales_invoice_detail', pk=invoice.sales_invoice_no)
    else:
        form = SalesInvoiceForm()
    
    context = {
        'form': form,
        'title': 'Add Sales Invoice',
        'preview_invoice_no': preview_invoice_no
    }
    return render(request, 'sales/sales_invoice_form.html', context)

@login_required
def sales_invoice_detail(request, pk):
    invoice = get_object_or_404(SalesInvoiceMaster, sales_invoice_no=pk)
    
    # Get all sales under this invoice
    sales = SalesMaster.objects.filter(sales_invoice_no=pk)
    sales_line_count, unique_product_count = _sales_line_counts(sales)
    
    # Calculate products total
    from django.db.models import Sum
    products_total = sales.aggregate(total=Sum('sale_total_amount'))['total'] or 0
    
    # Calculate bill summary (handle both flat and percentage discount modes)
    bill_subtotal = 0
    bill_discount = 0
    bill_taxable = 0
    bill_cgst = 0
    bill_sgst = 0
    calculated_total_tax = 0
    for sale in sales:
        base = float(sale.sale_rate) * float(sale.sale_quantity)
        raw_discount = float(sale.sale_discount)
        mode = getattr(sale, 'sale_calculation_mode', 'flat') or 'flat'
        if mode == 'percentage':
            discount_amt = round(base * raw_discount / 100, 2)
            tax_discount_amt = base * raw_discount / 100
        else:
            discount_amt = raw_discount
            tax_discount_amt = raw_discount
        # Attach computed discount amount to sale object for template use
        sale.discount_amt = discount_amt
        after_discount = base - discount_amt
        tax_after_discount = base - tax_discount_amt
        bill_subtotal += base
        bill_discount += discount_amt
        bill_taxable += after_discount
        bill_cgst += (after_discount * float(sale.sale_cgst)) / 100
        bill_sgst += (after_discount * float(sale.sale_sgst)) / 100
        calculated_total_tax += (
            tax_after_discount * (float(sale.sale_cgst) + float(sale.sale_sgst)) / 100
        )
    selected_total_tax = (
        invoice.total_tax
        if invoice.total_tax is not None
        else calculated_total_tax
    )
    if invoice.total_tax is not None:
        products_total += invoice.total_tax - calculated_total_tax
    
    # Get all payments for this invoice
    payments = SalesInvoicePaid.objects.filter(sales_ip_invoice_no=pk).order_by('-sales_payment_date')
    initial_cash_payments = payments.filter(
        sales_payment_mode__iexact='cash',
        sales_payment_ref_no='',
    )
    has_initial_cash_payment = initial_cash_payments.exists()
    edit_initial_cash_amount = sum(
        float(payment.sales_payment_amount or 0)
        for payment in initial_cash_payments
    )
    advance_applied_by_ledger = AdvanceLedger.objects.filter(
        party_type='customer',
        customer=invoice.customerid,
        entry_type='adjusted',
        invoice_ref=invoice.sales_invoice_no,
    ).aggregate(total=Sum('amount'))['total'] or 0
    advance_applied_by_payment = payments.filter(
        sales_payment_mode__iexact='Customer Advance'
    ).aggregate(total=Sum('sales_payment_amount'))['total'] or 0
    edit_customer_advance_applied = max(
        float(advance_applied_by_ledger),
        float(advance_applied_by_payment),
    )
    edit_customer_return_credit_available = sum(
        (
            amount for _, amount in customer_return_credit_balances(
                invoice.customerid
            )
        ),
        Decimal('0.00'),
    )
    edit_customer_advance_available = customer_available_advance(invoice.customerid)
    
    # Get customers, products and invoice series for edit modal
    customers = CustomerMaster.objects.all().order_by('customer_name')
    products = ProductMaster.objects.all().order_by('product_name')
    invoice_series = InvoiceSeries.objects.filter(is_active=True).order_by('series_name')
    
    context = {
        'invoice': invoice,
        'sales': sales,
        'sales_line_count': sales_line_count,
        'unique_product_count': unique_product_count,
        'products_total': products_total,
        'bill_subtotal': round(bill_subtotal, 2),
        'bill_discount': round(bill_discount, 2),
        'bill_taxable': round(bill_taxable, 2),
        'bill_cgst': round(bill_cgst, 2),
        'bill_sgst': round(bill_sgst, 2),
        'selected_total_tax': selected_total_tax,
        'edit_total_tax_is_manual': (
            invoice.total_tax is not None
            and abs(invoice.total_tax - calculated_total_tax) > 0.005
        ),
        'payments': payments,
        'has_initial_cash_payment': has_initial_cash_payment,
        'edit_initial_cash_amount': edit_initial_cash_amount,
        'edit_customer_advance_applied': edit_customer_advance_applied,
        'edit_customer_return_credit_available': edit_customer_return_credit_available,
        'edit_customer_advance_available': edit_customer_advance_available,
        'customers': customers,
        'products': products,
        'invoice_series': invoice_series,
        'title': f'Sales Invoice #{invoice.sales_invoice_no}'
    }
    return render(request, 'sales/sales_invoice_detail.html', context)


def _sales_line_counts(sales):
    """Count invoice rows separately from distinct medicine products."""
    product_ids = set()
    line_count = 0
    for sale in sales:
        line_count += 1
        product_ids.add(sale.productid_id)
    return line_count, len(product_ids)


@login_required
def add_sale(request, invoice_id):
    invoice = get_object_or_404(SalesInvoiceMaster, sales_invoice_no=invoice_id)
    
    if request.method == 'POST':
        form = SalesForm(request.POST)
        if form.is_valid():
            sale = form.save(commit=False)
            
            # Set additional fields
            sale.sales_invoice_no = invoice
            sale.customerid = invoice.customerid
            
            # Check stock availability first
            from .utils import get_batch_stock_status
            batch_quantity, batch_free_qty, is_available = get_batch_stock_status(
                sale.productid.productid, sale.product_batch_no
            )
            
            # If product is out of stock, show an error and don't save
            if not is_available:
                messages.error(request, f"Cannot add sale. Product {sale.productid.product_name} with batch {sale.product_batch_no} is out of stock.")
                context = {
                    'form': form,
                    'invoice': invoice,
                    'title': 'Add Sale'
                }
                return render(request, 'sales/sales_form.html', context)
            
            # If not enough quantity available, show error and don't save
            if batch_quantity < sale.sale_quantity:
                messages.error(request, f"Cannot add sale. Only {batch_quantity} units available for product {sale.productid.product_name} with batch {sale.product_batch_no}.")
                context = {
                    'form': form,
                    'invoice': invoice,
                    'title': 'Add Sale'
                }
                return render(request, 'sales/sales_form.html', context)
            
            # Get product details from the selected product
            product = sale.productid
            sale.product_name = product.product_name
            sale.product_company = product.product_company
            sale.product_packing = product.product_packing
            
            # Ensure expiry date is in MM-YYYY format
            if sale.product_expiry:
                try:
                    # If it's in YYYY-MM-DD format, convert to MM-YYYY
                    if len(sale.product_expiry) == 10 and '-' in sale.product_expiry:
                        parts = sale.product_expiry.split('-')
                        if len(parts[0]) == 4:  # YYYY-MM-DD format
                            sale.product_expiry = f"{parts[1]}-{parts[0]}"
                except:
                    pass  # Keep original format if conversion fails
            
            # Get batch-specific rates if available
            batch_specific_rate = None
            if sale.product_batch_no:
                try:
                    batch_specific_rate = SaleRateMaster.objects.get(
                        productid=product, 
                        product_batch_no=sale.product_batch_no
                    )
                except SaleRateMaster.DoesNotExist:
                    batch_specific_rate = None
            
            # Get MRP from purchase record for this batch
            try:
                purchase_record = PurchaseMaster.objects.filter(
                    productid=product,
                    product_batch_no=sale.product_batch_no
                ).first()
                fallback_mrp = purchase_record.product_MRP if purchase_record else 0.0
            except:
                fallback_mrp = 0.0
            
            # Set appropriate rate based on customer type and selected rate type
            if form.cleaned_data.get('custom_rate') and sale.rate_applied == 'custom':
                # Use the custom rate provided
                sale.sale_rate = form.cleaned_data.get('custom_rate')
            elif sale.rate_applied == 'A':
                if batch_specific_rate:
                    sale.sale_rate = batch_specific_rate.rate_A
                else:
                    sale.sale_rate = fallback_mrp  # Fallback to MRP
            elif sale.rate_applied == 'B':
                if batch_specific_rate:
                    sale.sale_rate = batch_specific_rate.rate_B
                else:
                    sale.sale_rate = fallback_mrp  # Fallback to MRP
            elif sale.rate_applied == 'C':
                if batch_specific_rate:
                    sale.sale_rate = batch_specific_rate.rate_C
                else:
                    sale.sale_rate = fallback_mrp  # Fallback to MRP
            
            # Calculate base price for all units
            base_price = sale.sale_rate * sale.sale_quantity
            
            # Apply discount first
            if sale.sale_calculation_mode == 'flat':
                # Flat discount amount
                discounted_amount = base_price - sale.sale_discount
            else:
                # Percentage discount
                discounted_amount = base_price * (1 - (sale.sale_discount / 100))
            
            # Then add GST to the discounted amount
            sale.sale_total_amount = discounted_amount * (1 + (sale.sale_igst / 100))
            
            sale.save()
            
            messages.success(request, f"Sale for {sale.product_name} added successfully!")
            return redirect('sales_invoice_detail', pk=invoice_id)
    else:
        form = SalesForm()
    
    context = {
        'form': form,
        'invoice': invoice,
        'title': 'Add Sale'
    }
    return render(request, 'sales/sales_form.html', context)

@login_required
def edit_sale(request, invoice_id, sale_id):
    invoice = get_object_or_404(SalesInvoiceMaster, sales_invoice_no=invoice_id)
    sale = get_object_or_404(SalesMaster, id=sale_id)
    
    # Ensure this sale belongs to the specified invoice
    if sale.sales_invoice_no.sales_invoice_no != invoice.sales_invoice_no:
        messages.error(request, "This sale does not belong to the specified invoice.")
        return redirect('sales_invoice_detail', pk=invoice_id)
    
    if request.method == 'POST':
        form = SalesForm(request.POST, instance=sale)
        if form.is_valid():
            sale = form.save(commit=False)
            
            # Validate stock for edit operation
            from .stock_validation import validate_edit_sale_stock
            
            stock_validation = validate_edit_sale_stock(
                sale_id,
                sale.productid.productid,
                sale.product_batch_no,
                sale.sale_quantity
            )
            
            if not stock_validation['valid']:
                messages.error(request, f"Cannot update sale. {stock_validation['message']}")
                context = {
                    'form': form,
                    'invoice': invoice,
                    'sale': sale,
                    'title': 'Edit Sale',
                    'is_edit': True
                }
                return render(request, 'sales/sales_form.html', context)
            
            # Get product details from the selected product
            product = sale.productid
            sale.product_name = product.product_name
            sale.product_company = product.product_company
            sale.product_packing = product.product_packing
            
            # Ensure expiry date is in MM-YYYY format
            if sale.product_expiry:
                try:
                    # If it's in YYYY-MM-DD format, convert to MM-YYYY
                    if len(sale.product_expiry) == 10 and '-' in sale.product_expiry:
                        parts = sale.product_expiry.split('-')
                        if len(parts[0]) == 4:  # YYYY-MM-DD format
                            sale.product_expiry = f"{parts[1]}-{parts[0]}"
                except:
                    pass  # Keep original format if conversion fails
            
            # Get batch-specific rates if available
            batch_specific_rate = None
            if sale.product_batch_no:
                try:
                    batch_specific_rate = SaleRateMaster.objects.get(
                        productid=product, 
                        product_batch_no=sale.product_batch_no
                    )
                except SaleRateMaster.DoesNotExist:
                    batch_specific_rate = None
            
            # Get MRP from purchase record for this batch
            try:
                purchase_record = PurchaseMaster.objects.filter(
                    productid=product,
                    product_batch_no=sale.product_batch_no
                ).first()
                fallback_mrp = purchase_record.product_MRP if purchase_record else 0.0
            except:
                fallback_mrp = 0.0
            
            # Set appropriate rate based on customer type and selected rate type
            if form.cleaned_data.get('custom_rate') and sale.rate_applied == 'custom':
                # Use the custom rate provided
                sale.sale_rate = form.cleaned_data.get('custom_rate')
            elif sale.rate_applied == 'A':
                if batch_specific_rate:
                    sale.sale_rate = batch_specific_rate.rate_A
                else:
                    sale.sale_rate = fallback_mrp  # Fallback to MRP
            elif sale.rate_applied == 'B':
                if batch_specific_rate:
                    sale.sale_rate = batch_specific_rate.rate_B
                else:
                    sale.sale_rate = fallback_mrp  # Fallback to MRP
            elif sale.rate_applied == 'C':
                if batch_specific_rate:
                    sale.sale_rate = batch_specific_rate.rate_C
                else:
                    sale.sale_rate = fallback_mrp  # Fallback to MRP
            
            # Calculate base price for all units
            base_price = sale.sale_rate * sale.sale_quantity
            
            # Apply discount first
            if sale.sale_calculation_mode == 'flat':
                # Flat discount amount
                discounted_amount = base_price - sale.sale_discount
            else:
                # Percentage discount
                discounted_amount = base_price * (1 - (sale.sale_discount / 100))
            
            # Then add GST to the discounted amount
            sale.sale_total_amount = discounted_amount * (1 + (sale.sale_igst / 100))
            
            sale.save()
            
            messages.success(request, f"Sale for {sale.product_name} updated successfully!")
            return redirect('sales_invoice_detail', pk=invoice_id)
    else:
        form = SalesForm(instance=sale)
    
    context = {
        'form': form,
        'invoice': invoice,
        'sale': sale,
        'title': 'Edit Sale',
        'is_edit': True
    }
    return render(request, 'sales/sales_form.html', context)
@login_required
def delete_user(request, pk):
    if not request.user.user_type == 'admin':
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('user_list')
        
    user = get_object_or_404(Web_User, id=pk)
    
    if request.method == 'POST':
        username = user.username
        try:
            user.delete()
            messages.success(request, f"User '{username}' deleted successfully!")
        except Exception as e:
            messages.error(request, f"Cannot delete user. Error: {str(e)}")
        return redirect('user_list')
    
    context = {
        'user': user,
        'title': 'Delete User'
    }
    return render(request, 'user_confirm_delete.html', context)

@login_required
def edit_sales_invoice(request, pk):
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    
    invoice = get_object_or_404(SalesInvoiceMaster, sales_invoice_no=pk)
    
    try:
        from decimal import Decimal, InvalidOperation

        new_invoice_no = request.POST.get('sales_invoice_no', pk).strip()
        new_date = request.POST.get('sales_invoice_date')
        new_customer_id = request.POST.get('customerid')
        new_series_id = request.POST.get('invoice_series_id')
        new_transport = float(request.POST.get('sales_transport_charges', 0) or 0)
        new_whole_discount = float(request.POST.get('whole_discount_amount', 0) or 0)
        initial_payment_mode = (request.POST.get('initial_payment_mode') or '').strip().lower()
        if initial_payment_mode not in {'cash', 'credit'}:
            return JsonResponse({
                'success': False,
                'error': 'Select Cash or Credit as the payment mode.',
            })
        if (
            new_customer_id
            and str(new_customer_id) != str(invoice.customerid_id)
            and (
                SalesInvoicePaid.objects.filter(sales_ip_invoice_no=invoice).exists()
                or invoice.applied_return_credits.exists()
            )
        ):
            return JsonResponse({
                'success': False,
                'error': 'Customer cannot be changed after invoice payments or return credit have been applied.',
            })
        submitted_total_tax = request.POST.get('total_tax')
        total_tax_is_manual = request.POST.get('total_tax_is_manual')
        if total_tax_is_manual == 'false':
            total_tax = None
        elif submitted_total_tax not in (None, ''):
            try:
                total_tax = Decimal(submitted_total_tax)
            except InvalidOperation:
                return JsonResponse({'success': False, 'error': 'Total tax must be a valid amount'})
            if not total_tax.is_finite() or total_tax < 0:
                return JsonResponse({'success': False, 'error': 'Total tax must be a valid non-negative amount'})
            total_tax = float(total_tax)
        elif total_tax_is_manual == 'true':
            return JsonResponse({'success': False, 'error': 'Enter a total tax amount'})
        else:
            total_tax = invoice.total_tax

        # Handle invoice number change
        if new_invoice_no and new_invoice_no != pk:
            # Check if new invoice no already exists
            if SalesInvoiceMaster.objects.filter(sales_invoice_no=new_invoice_no).exclude(sales_invoice_no=pk).exists():
                return JsonResponse({'success': False, 'error': f'Invoice number {new_invoice_no} already exists'})
            
            # Rename: create new invoice, move all related records, delete old
            with transaction.atomic():
                # Update all SalesMaster records to point to new invoice no
                # We need to create new invoice first, then update FK references
                old_invoice_no = pk
                
                # Create new invoice with new number
                new_invoice = SalesInvoiceMaster.objects.create(
                    sales_invoice_no=new_invoice_no,
                    sales_invoice_date=new_date or invoice.sales_invoice_date,
                    customerid_id=new_customer_id or invoice.customerid_id,
                    invoice_series_id=new_series_id if new_series_id else invoice.invoice_series_id,
                    sales_transport_charges=new_transport,
                    sales_invoice_paid=invoice.sales_invoice_paid,
                    whole_discount_amount=new_whole_discount,
                    total_tax=total_tax,
                )
                
                # Move all sales items
                SalesMaster.objects.filter(sales_invoice_no=old_invoice_no).update(sales_invoice_no=new_invoice_no)
                
                # Move all payments
                SalesInvoicePaid.objects.filter(sales_ip_invoice_no=old_invoice_no).update(sales_ip_invoice_no=new_invoice_no)
                SalesReturnCreditAdjustment.objects.filter(
                    sales_invoice=invoice
                ).update(sales_invoice=new_invoice)
                AdvanceLedger.objects.filter(
                    party_type='customer',
                    customer=invoice.customerid,
                    entry_type='adjusted',
                    invoice_ref=old_invoice_no,
                ).update(invoice_ref=new_invoice_no)
                
                # Process products data if provided
                products_data = request.POST.get('products_data')
                if products_data:
                    try:
                        products = json.loads(products_data)
                        SalesMaster.objects.filter(sales_invoice_no=new_invoice_no).delete()
                        for product_data in products:
                            try:
                                product = ProductMaster.objects.get(productid=product_data['productid'])
                                base_price = float(product_data['sale_rate']) * float(product_data['quantity'])
                                discount = float(product_data.get('discount', 0))
                                cgst = float(product_data.get('cgst', 0))
                                sgst = float(product_data.get('sgst', 0))
                                discounted_amount = base_price - discount if product_data.get('calculation_mode', 'flat') == 'flat' else base_price * (1 - discount / 100)
                                total_amount = discounted_amount * (1 + (cgst + sgst) / 100)
                                expiry_date = product_data.get('expiry', '')
                                if expiry_date and len(expiry_date) == 10 and '-' in expiry_date:
                                    parts = expiry_date.split('-')
                                    if len(parts[0]) == 4:
                                        expiry_date = f"{parts[1]}-{parts[0]}"
                                rate_applied = product_data.get('rate_applied') or (new_invoice.customerid.customer_type.split('-')[1] if '-' in new_invoice.customerid.customer_type else 'A')
                                SalesMaster.objects.create(
                                    sales_invoice_no=new_invoice,
                                    customerid=new_invoice.customerid,
                                    productid=product,
                                    product_name=product.product_name,
                                    product_company=product.product_company,
                                    product_packing=product.product_packing,
                                    product_batch_no=product_data.get('batch_no', ''),
                                    product_expiry=expiry_date,
                                    product_MRP=float(product_data.get('mrp', 0)),
                                    sale_rate=float(product_data.get('sale_rate', 0)),
                                    sale_quantity=float(product_data.get('quantity', 0)),
                                    sale_free_qty=float(product_data.get('free_qty', 0)),
                                    sale_discount=discount,
                                    sale_calculation_mode=product_data.get('calculation_mode', 'flat'),
                                    sale_cgst=cgst,
                                    sale_sgst=sgst,
                                    rate_applied=rate_applied,
                                    sale_total_amount=total_amount
                                )
                            except ProductMaster.DoesNotExist:
                                continue
                    except json.JSONDecodeError:
                        pass
                
                _apply_sales_invoice_edit_settlements(
                    new_invoice,
                    initial_payment_mode,
                    apply_return_credit=request.POST.get('apply_return_credit') == 'on',
                    apply_customer_advance=request.POST.get('apply_customer_advance') == 'on',
                )

                # Delete old invoice
                SalesInvoiceMaster.objects.filter(sales_invoice_no=old_invoice_no).delete()
                
                return JsonResponse({'success': True, 'message': f'Sales Invoice updated to #{new_invoice_no}!', 'new_invoice_no': new_invoice_no})
        
        # No invoice number change — just update fields
        with transaction.atomic():
            invoice.sales_invoice_date = new_date
            invoice.customerid_id = new_customer_id
            if new_series_id:
                invoice.invoice_series_id = new_series_id
            invoice.sales_transport_charges = new_transport
            invoice.whole_discount_amount = new_whole_discount
            invoice.total_tax = total_tax
            
            products_data = request.POST.get('products_data')
            if products_data:
                try:
                    products = json.loads(products_data)
                    SalesMaster.objects.filter(sales_invoice_no=invoice).delete()
                    for product_data in products:
                        try:
                            product = ProductMaster.objects.get(productid=product_data['productid'])
                            base_price = float(product_data['sale_rate']) * float(product_data['quantity'])
                            discount = float(product_data.get('discount', 0))
                            cgst = float(product_data.get('cgst', 0))
                            sgst = float(product_data.get('sgst', 0))
                            discounted_amount = base_price - discount if product_data.get('calculation_mode', 'flat') == 'flat' else base_price * (1 - discount / 100)
                            total_amount = discounted_amount * (1 + (cgst + sgst) / 100)
                            expiry_date = product_data.get('expiry', '')
                            if expiry_date and len(expiry_date) == 10 and '-' in expiry_date:
                                parts = expiry_date.split('-')
                                if len(parts[0]) == 4:
                                    expiry_date = f"{parts[1]}-{parts[0]}"
                            rate_applied = product_data.get('rate_applied') or (invoice.customerid.customer_type.split('-')[1] if '-' in invoice.customerid.customer_type else 'A')
                            SalesMaster.objects.create(
                                sales_invoice_no=invoice,
                                customerid=invoice.customerid,
                                productid=product,
                                product_name=product.product_name,
                                product_company=product.product_company,
                                product_packing=product.product_packing,
                                product_batch_no=product_data.get('batch_no', ''),
                                product_expiry=expiry_date,
                                product_MRP=float(product_data.get('mrp', 0)),
                                sale_rate=float(product_data.get('sale_rate', 0)),
                                sale_quantity=float(product_data.get('quantity', 0)),
                                sale_free_qty=float(product_data.get('free_qty', 0)),
                                sale_discount=discount,
                                sale_calculation_mode=product_data.get('calculation_mode', 'flat'),
                                sale_cgst=cgst,
                                sale_sgst=sgst,
                                rate_applied=rate_applied,
                                sale_total_amount=total_amount
                            )
                        except ProductMaster.DoesNotExist:
                            continue
                except json.JSONDecodeError:
                    pass
            
            invoice.save()
            _apply_sales_invoice_edit_settlements(
                invoice,
                initial_payment_mode,
                apply_return_credit=request.POST.get('apply_return_credit') == 'on',
                apply_customer_advance=request.POST.get('apply_customer_advance') == 'on',
            )
        
        return JsonResponse({'success': True, 'message': f'Sales Invoice #{pk} updated successfully!'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})

@login_required
def delete_sales_invoice(request, pk):
    if not request.user.user_type.lower() in ['admin']:
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('sales_invoice_list')
        
    invoice = get_object_or_404(SalesInvoiceMaster, sales_invoice_no=pk)
    
    if request.method == 'POST':
        # Store invoice number before deletion with proper handling
        invoice_no = str(invoice.sales_invoice_no) if invoice.sales_invoice_no else str(pk)
        
        # Debug logging
        print(f"Deleting invoice: {invoice_no}")
        print(f"Invoice object: {invoice}")
        print(f"Invoice PK: {pk}")
        
        try:
            from .models import CustomerChallanMaster, CustomerChallanMaster2
            
            # Move challan entries back from CustomerChallanMaster2 to CustomerChallanMaster
            sales = SalesMaster.objects.filter(sales_invoice_no=invoice)
            moved_back = 0
            for sale in sales:
                if sale.source_challan_no:
                    challan_entries = CustomerChallanMaster2.objects.filter(
                        customer_challan_no=sale.source_challan_no,
                        product_id=sale.productid,
                        product_batch_no=sale.product_batch_no
                    )
                    for entry in challan_entries:
                        CustomerChallanMaster.objects.create(
                            customer_challan_id=entry.customer_challan_id,
                            customer_challan_no=entry.customer_challan_no,
                            customer_name=entry.customer_name,
                            product_id=entry.product_id,
                            product_name=entry.product_name,
                            product_company=entry.product_company,
                            product_packing=entry.product_packing,
                            product_batch_no=entry.product_batch_no,
                            product_expiry=entry.product_expiry,
                            product_mrp=entry.product_mrp,
                            sale_rate=entry.sale_rate,
                            sale_quantity=entry.sale_quantity,
                            sale_free_qty=entry.sale_free_qty,
                            sale_discount=entry.sale_discount,
                            sale_cgst=entry.sale_cgst,
                            sale_sgst=entry.sale_sgst,
                            sale_total_amount=entry.sale_total_amount,
                            sales_entry_date=entry.sales_entry_date,
                            rate_applied=entry.rate_applied
                        )
                        entry.delete()
                        moved_back += 1
            
            with transaction.atomic():
                _restore_customer_advance_payments_before_invoice_delete(invoice)
                invoice.delete()
            msg = f"Sales Invoice #{invoice_no} deleted successfully!"
            if moved_back > 0:
                msg += f" {moved_back} challan entries restored."
            messages.success(request, msg)
        except Exception as e:
            messages.error(request, f"Cannot delete invoice. Error: {str(e)}")
        return redirect('sales_invoice_list')
    
    context = {
        'invoice': invoice,
        'title': 'Delete Sales Invoice'
    }
    return render(request, 'sales/sales_invoice_confirm_delete.html', context)

@login_required
def delete_sale(request, invoice_id, sale_id):
    invoice = get_object_or_404(SalesInvoiceMaster, sales_invoice_no=invoice_id)
    sale = get_object_or_404(SalesMaster, id=sale_id)
    
    if sale.sales_invoice_no.sales_invoice_no != invoice.sales_invoice_no:
        messages.error(request, "This sale does not belong to the specified invoice.")
        return redirect('sales_invoice_detail', pk=invoice_id)
    
    if not request.user.user_type.lower() in ['admin']:
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('sales_invoice_detail', pk=invoice_id)
    
    if request.method == 'POST':
        product_name = sale.product_name
        try:
            sale.delete()
            messages.success(request, f"Sale for {product_name} deleted successfully!")
        except Exception as e:
            messages.error(request, f"Cannot delete sale. Error: {str(e)}")
        return redirect('sales_invoice_detail', pk=invoice_id)
    
    context = {
        'invoice': invoice,
        'sale': sale,
        'title': 'Delete Sale'
    }
    return render(request, 'sales/sale_confirm_delete.html', context)

@login_required
def add_invoice_with_products(request):
    # Import the function from combined_invoice_view
    from .combined_invoice_view import add_invoice_with_products as combined_view
    return combined_view(request)


def _auto_adjust_customer_advance(invoice):
    """Auto-adjust customer advance against a newly created sales invoice.
    Returns a message string if advance was used, else empty string."""
    from .models import CustomerAdvance, SalesInvoicePaid, AdvanceLedger
    from decimal import Decimal, ROUND_HALF_UP
    from datetime import date
    from django.db import transaction

    customer = invoice.customerid
    inv_paid = Decimal(str(invoice.sales_invoice_paid or 0))
    inv_balance = Decimal(str(invoice.balance_due or 0))

    if inv_balance <= 0:
        return ''

    advance_qs = list(CustomerAdvance.objects.filter(customer=customer, amount__gt=0).order_by('receipt_date'))
    if not advance_qs:
        return ''

    advance_used = Decimal('0')
    today = date.today()

    with transaction.atomic():
        for adv in advance_qs:
            if inv_balance <= 0:
                break
            adv_amount = Decimal(str(adv.amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            apply_adv = min(adv_amount, inv_balance)
            SalesInvoicePaid.objects.create(
                sales_ip_invoice_no=invoice,
                customer_advance=adv,
                sales_payment_date=today,
                sales_payment_amount=float(apply_adv),
                sales_payment_mode='Customer Advance',
                sales_payment_ref_no=adv.reference_no
            )
            AdvanceLedger.objects.create(
                party_type='customer', customer=customer,
                customer_advance=adv,
                entry_type='adjusted', amount=float(apply_adv),
                entry_date=today, invoice_ref=invoice.sales_invoice_no,
                narration=f'Advance adjusted against Invoice {invoice.sales_invoice_no}'
            )
            inv_balance -= apply_adv
            inv_paid += apply_adv
            adv.amount = float(adv_amount - apply_adv)
            adv.save()
            advance_used += apply_adv

    if advance_used > 0:
        return f'(Rs.{advance_used} auto-adjusted from advance)'
    return ''


@login_required
def add_sales_invoice_with_products(request):
    from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
    from .year_filter_utils import (
        get_current_financial_year,
        get_financial_year_dates,
        is_date_in_financial_year,
    )

    current_fy = int(request.session.get('selected_year', get_current_financial_year()))
    fy_start, fy_end = get_financial_year_dates(current_fy)

    def convert_date_format(date_str):
        """Convert DDMM format to YYYY-MM-DD format"""
        from datetime import datetime
        
        if not date_str:
            return datetime.now().date()
        
        # Handle YYYY-MM-DD format (already correct)
        if len(date_str) == 10 and '-' in date_str:
            try:
                return datetime.strptime(date_str, '%Y-%m-%d').date()
            except ValueError:
                pass
        
        # Handle DDMM format
        if len(date_str) == 4 and date_str.isdigit():
            day = int(date_str[:2])
            month = int(date_str[2:4])
            year = datetime.now().year
            try:
                return datetime(year, month, day).date()
            except ValueError:
                return datetime.now().date()
        
        # Handle DD/MM format
        if '/' in date_str and len(date_str.split('/')) == 2:
            try:
                day, month = date_str.split('/')
                year = datetime.now().year
                return datetime(year, int(month), int(day)).date()
            except ValueError:
                return datetime.now().date()
        
        # Default to current date if format is unrecognized
        return datetime.now().date()
    
    if request.method == 'POST':
        try:
            # Debug: Print POST data
            print("POST Data:", request.POST)
            
            invoice_form = SalesInvoiceForm(request.POST)
            
            # Debug: Check form validity
            print("Form is valid:", invoice_form.is_valid())
            if not invoice_form.is_valid():
                print("Form errors:", invoice_form.errors)
                messages.error(request, f"Form validation failed: {invoice_form.errors}")

            if invoice_form.is_valid() and not is_date_in_financial_year(
                invoice_form.cleaned_data.get('sales_invoice_date'), current_fy
            ):
                invoice_form.add_error(
                    'sales_invoice_date',
                    f'Invoice date must be within FY {current_fy}-{str(current_fy + 1)[2:]}.'
                )
                        
            if invoice_form.is_valid():
                payment_mode = request.POST.get('initial_payment_mode', '').strip().lower()
                if payment_mode not in {'cash', 'credit'}:
                    messages.error(request, 'Select Cash or Credit as the payment mode.')
                    return redirect('add_sales_invoice_with_products')
                customer = invoice_form.cleaned_data['customerid']
                if (
                    request.POST.get('apply_return_credit') == 'on'
                    and not customer_return_credit_balances(customer)
                ):
                    messages.error(request, 'This customer has no available sales-return credit.')
                    return redirect('add_sales_invoice_with_products')
                if (
                    request.POST.get('apply_customer_advance') == 'on'
                    and customer_available_advance(customer) <= 0
                ):
                    messages.error(request, 'This customer has no available advance.')
                    return redirect('add_sales_invoice_with_products')

                submitted_total_tax = request.POST.get('total_tax')
                total_tax_is_manual = request.POST.get('total_tax_is_manual') == 'true'
                if total_tax_is_manual and submitted_total_tax in (None, ''):
                    messages.error(request, 'Enter a total tax amount.')
                    return redirect('add_sales_invoice_with_products')
                if total_tax_is_manual:
                    try:
                        total_tax = Decimal(submitted_total_tax)
                    except InvalidOperation:
                        messages.error(request, 'Total tax must be a valid amount.')
                        return redirect('add_sales_invoice_with_products')
                    if not total_tax.is_finite() or total_tax < 0:
                        messages.error(request, 'Total tax must be a valid non-negative amount.')
                        return redirect('add_sales_invoice_with_products')
                else:
                    total_tax = None

                # Create sales invoice
                invoice = invoice_form.save(commit=False)
                # Get series from form data
                series_id = request.POST.get('invoice_series')
                from .year_filter_utils import get_current_financial_year as _get_fy
                fy_year_val = request.session.get('selected_year', _get_fy())
                invoice.sales_invoice_no = generate_sales_invoice_number(series_id, fy_year=fy_year_val)
                
                # Set series if provided
                if series_id:
                    try:
                        invoice.invoice_series = InvoiceSeries.objects.get(series_id=series_id)
                    except InvoiceSeries.DoesNotExist:
                        pass
                invoice.sales_invoice_paid = 0
                invoice.total_tax = float(total_tax) if total_tax is not None else None
                
                # Convert date format if needed
                if hasattr(invoice, 'sales_invoice_date'):
                    if isinstance(invoice.sales_invoice_date, str):
                        invoice.sales_invoice_date = convert_date_format(invoice.sales_invoice_date)
                
                # Debug: Print invoice data before save
                print(f"Saving invoice: {invoice.sales_invoice_no}, Date: {invoice.sales_invoice_date}, Customer: {invoice.customerid}")
                
                invoice.save()
                print("Invoice saved successfully!")
                
                # Extract customer rate type for rate_applied
                customer_rate_type = invoice.customerid.customer_type  # 'TYPE-A', 'TYPE-B', or 'TYPE-C'
                rate_letter = customer_rate_type.split('-')[1] if '-' in customer_rate_type else 'A'
                print(f"Customer rate type: {customer_rate_type}, Rate letter: {rate_letter}")
                
                # Process products data
                products_data = request.POST.get('products_data')
                print(f"Products data received: {products_data}")
                
                sales_created_count = 0
                
                if products_data:
                    try:
                        products = json.loads(products_data)
                        print(f"Parsed {len(products)} products")
                        
                        sales_to_create = []
                        
                        # Validate all products first
                        for i, product_data in enumerate(products):
                            print(f"Processing product {i+1}: {product_data}")
                            
                            if not product_data.get('productid'):
                                print(f"Skipping product {i+1}: No product ID")
                                continue
                                
                            try:
                                product = ProductMaster.objects.get(productid=product_data['productid'])
                                print(f"Found product: {product.product_name}")
                            except ProductMaster.DoesNotExist:
                                error_msg = f"Product with ID {product_data['productid']} not found."
                                print(error_msg)
                                messages.error(request, error_msg)
                                continue
                            
                            # Skip stock validation for challan products
                            is_challan_product = bool(
                                product_data.get('source_challan_no') or
                                product_data.get('challan_no') or
                                product_data.get('from_challan')
                            )
                            
                            if not is_challan_product:
                                # Check stock availability only for non-challan products
                                batch_quantity, batch_free_qty, is_available = get_batch_stock_status(
                                    product.productid, product_data['batch_no']
                                )
                                
                                sale_quantity = float(product_data['quantity'])
                                print(f"Stock check - Available: {batch_quantity}, Required: {sale_quantity}")
                                
                                if not is_available:
                                    error_msg = f"Product {product.product_name} batch {product_data['batch_no']} is out of stock."
                                    print(error_msg)
                                    messages.error(request, error_msg)
                                    continue
                                
                                if batch_quantity < sale_quantity:
                                    error_msg = f"Insufficient stock for {product.product_name} batch {product_data['batch_no']}. Available: {batch_quantity}, Required: {sale_quantity}"
                                    print(error_msg)
                                    messages.error(request, error_msg)
                                    continue
                            else:
                                print(f"✅ Skipping stock validation for challan product: {product.product_name}")
                                sale_quantity = float(product_data['quantity'])
                            
                            # Calculate total amount
                            sale_rate = float(product_data.get('sale_rate', 0))
                            base_price = sale_rate * sale_quantity
                            discount = float(product_data.get('discount', 0))
                            cgst = float(product_data.get('cgst', 0))
                            sgst = float(product_data.get('sgst', 0))
                            igst = cgst + sgst
                            
                            if product_data.get('calculation_mode', 'flat') == 'flat':
                                discounted_amount = base_price - discount
                            else:
                                discounted_amount = base_price * (1 - (discount / 100))
                            
                            total_amount = discounted_amount * (1 + (igst / 100))
                            
                            print(f"Calculated total: {total_amount}")
                            
                            # Convert expiry date to MM-YYYY format for SalesMaster
                            expiry_date = product_data.get('expiry', '')
                            if expiry_date:
                                try:
                                    # If it's in YYYY-MM-DD format, convert to MM-YYYY
                                    if len(expiry_date) == 10 and '-' in expiry_date:
                                        parts = expiry_date.split('-')
                                        if len(parts[0]) == 4:  # YYYY-MM-DD format
                                            expiry_formatted = f"{parts[1]}-{parts[0]}"
                                        else:
                                            expiry_formatted = expiry_date
                                    # If already in MM-YYYY format, keep as is
                                    elif len(expiry_date) == 7 and '-' in expiry_date:
                                        expiry_formatted = expiry_date
                                    else:
                                        expiry_formatted = expiry_date
                                except:
                                    expiry_formatted = expiry_date
                            else:
                                expiry_formatted = ''
                            
                            # Prepare sale object
                            source_challan_date = product_data.get('source_challan_date')
                            if source_challan_date:
                                parsed_source_date = None
                                for source_date_format in ('%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y'):
                                    try:
                                        parsed_source_date = datetime.strptime(
                                            str(source_challan_date).strip(),
                                            source_date_format
                                        ).date()
                                        break
                                    except ValueError:
                                        continue
                                source_challan_date = parsed_source_date
                            else:
                                source_challan_date = None

                            sale_obj = SalesMaster(
                                sales_invoice_no=invoice,
                                customerid=invoice.customerid,
                                productid=product,
                                product_name=product.product_name,
                                product_company=product.product_company,
                                product_packing=product.product_packing,
                                product_batch_no=product_data['batch_no'],
                                product_expiry=expiry_formatted,
                                product_MRP=float(product_data['mrp']),
                                sale_rate=float(product_data['sale_rate']),
                                sale_quantity=sale_quantity,
                                sale_free_qty=float(product_data.get('free_qty', 0)),
                                sale_scheme=float(product_data.get('scheme', 0)),
                                sale_discount=discount,
                                sale_calculation_mode=product_data.get('calculation_mode', 'flat'),
                                sale_cgst=cgst,
                                sale_sgst=sgst,
                                rate_applied=product_data.get('rate_applied', rate_letter),
                                sale_total_amount=total_amount,
                                source_challan_no=product_data.get('source_challan_no'),
                                source_challan_date=source_challan_date
                            )
                            
                            sales_to_create.append(sale_obj)
                            print(f"Added sale object for {product.product_name}")
                        
                        # Bulk create all sales — suppress per-row cache signals
                        if sales_to_create:
                            from .signals import _cache_suppressed
                            from .inventory_cache import update_batch_cache, update_product_cache
                            _cache_suppressed.active = True
                            try:
                                SalesMaster.objects.bulk_create(sales_to_create)
                            finally:
                                _cache_suppressed.active = False
                            sales_created_count = len(sales_to_create)
                            print(f"Successfully created {sales_created_count} sales records")

                            # Keep Inventory 2 in sync. bulk_create bypasses post_save
                            # signals, so create the corresponding negative sale movements here.
                            from .models import InventoryTransaction
                            for sale_obj in sales_to_create:
                                sale_db = SalesMaster.objects.get(
                                    sales_invoice_no=invoice,
                                    productid=sale_obj.productid,
                                    product_batch_no=sale_obj.product_batch_no,
                                    product_expiry=sale_obj.product_expiry,
                                    sale_quantity=sale_obj.sale_quantity,
                                )
                                transaction_qs = InventoryTransaction.objects.filter(
                                    product=sale_obj.productid,
                                    batch_no=sale_obj.product_batch_no,
                                    transaction_type='CUSTOMER_CHALLAN',
                                    reference_number=sale_obj.source_challan_no,
                                ) if sale_obj.source_challan_no else InventoryTransaction.objects.none()

                                transaction_row = transaction_qs.first()
                                sale_remark = f'Sale to {invoice.customerid.customer_name}'
                                if sale_obj.source_challan_no:
                                    sale_remark += f' (from challan {sale_obj.source_challan_no})'
                                transaction_values = {
                                    'transaction_type': 'SALE',
                                    'reference_type': 'INVOICE',
                                    'reference_id': sale_db.id,
                                    'reference_number': invoice.sales_invoice_no,
                                    'transaction_date': sale_db.sale_entry_date,
                                    'quantity': -float(sale_obj.sale_quantity),
                                    'free_quantity': -float(sale_obj.sale_free_qty or 0),
                                    'rate': float(sale_obj.sale_rate),
                                    'mrp': float(sale_obj.product_MRP),
                                    'total_value': float(sale_obj.sale_rate * sale_obj.sale_quantity),
                                    'remarks': sale_remark,
                                }
                                if transaction_row:
                                    for field, value in transaction_values.items():
                                        setattr(transaction_row, field, value)
                                    transaction_row.save()
                                else:
                                    InventoryTransaction.objects.create(
                                        product=sale_obj.productid,
                                        batch_no=sale_obj.product_batch_no,
                                        expiry_date=sale_obj.product_expiry,
                                        **transaction_values,
                                    )

                            # Update cache ONCE per unique (product, batch) — not N times
                            seen_batches = set()
                            products_to_update = set()
                            for sale_obj in sales_to_create:
                                key = (sale_obj.productid.productid, sale_obj.product_batch_no, sale_obj.product_expiry)
                                if key not in seen_batches:
                                    seen_batches.add(key)
                                    try:
                                        update_batch_cache(*key)
                                    except Exception as cache_error:
                                        print(f"[WARN] batch cache: {cache_error}")
                                products_to_update.add(sale_obj.productid.productid)
                            for pid in products_to_update:
                                try:
                                    update_product_cache(pid)
                                except Exception as cache_error:
                                    print(f"[WARN] product cache: {cache_error}")
                            print(f"Cache updated for {len(products_to_update)} products, {len(seen_batches)} batches")
                        else:
                            print("No valid products to create sales records")
                            
                    except json.JSONDecodeError as e:
                        error_msg = f"Invalid products data format: {str(e)}"
                        print(error_msg)
                        messages.error(request, error_msg)
                        return redirect('add_sales_invoice_with_products')
                    except Exception as e:
                        error_msg = f"Error processing products: {str(e)}"
                        print(error_msg)
                        messages.error(request, error_msg)
                        return redirect('add_sales_invoice_with_products')
                else:
                    print("No products data received - creating header-only invoice")
                    messages.info(request, "📄 Sales Invoice created without products. You can add products later by editing the invoice.")
                

                # Apply a submitted whole discount after all product rows exist.
                # The amount is the source of truth because older forms can submit
                # the mode field as product_wise even when a whole discount is set.
                try:
                    whole_disc_val = Decimal(str(request.POST.get(
                        'whole_discount_value',
                        request.POST.get('whole_discount_amount', 0)
                    ) or 0))
                except (InvalidOperation, TypeError, ValueError):
                    whole_disc_val = Decimal('0')
                whole_disc_type = request.POST.get('whole_discount_type', 'flat')
                if whole_disc_val > 0:
                    products_sum = SalesMaster.objects.filter(sales_invoice_no=invoice).aggregate(t=Sum('sale_total_amount'))['t'] or 0
                    products_sum = Decimal(str(products_sum))
                    if whole_disc_type == 'percentage':
                        disc_amt = (products_sum * whole_disc_val / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    else:
                        disc_amt = whole_disc_val
                    disc_amt = max(Decimal('0'), min(disc_amt, products_sum))
                    invoice.whole_discount_amount = float(disc_amt)
                    invoice.save(update_fields=['whole_discount_amount'])

                apply_return_credit = request.POST.get('apply_return_credit') == 'on'
                apply_advance = request.POST.get('apply_customer_advance') == 'on'
                with transaction.atomic():
                    if apply_return_credit:
                        return_credit_balances = customer_return_credit_balances(
                            invoice.customerid,
                            lock=True,
                        )
                        available_credit = sum(
                            (amount for _, amount in return_credit_balances),
                            Decimal('0.00'),
                        )
                        apply_customer_return_credit(
                            invoice,
                            available_credit,
                            return_credit_balances,
                        )
                    if apply_advance:
                        apply_customer_advance(
                            invoice,
                            max(
                                Decimal('0.00'),
                                Decimal(str(invoice.balance_due or 0)),
                            ),
                        )

                    if payment_mode == 'cash':
                        cash_payment_amount = max(
                            Decimal('0'),
                            Decimal(str(invoice.balance_due or 0)),
                        ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        if cash_payment_amount > 0:
                            SalesInvoicePaid.objects.create(
                                sales_ip_invoice_no=invoice,
                                sales_payment_date=invoice.sales_invoice_date,
                                sales_payment_amount=float(cash_payment_amount),
                                sales_payment_mode='Cash',
                                sales_payment_ref_no='',
                            )
                        # The advance/credit adjustments may settle the invoice without cash.
                        if cash_payment_amount == 0:
                            invoice.refresh_from_db(fields=['sales_invoice_paid'])

                # Success message based on whether products were added
                if sales_created_count > 0:
                    unique_product_count = len({
                        sale_obj.productid_id for sale_obj in sales_to_create
                    })
                    success_msg = (
                        f"Sales Invoice #{invoice.sales_invoice_no} with "
                        f"{unique_product_count} unique products across "
                        f"{sales_created_count} batch lines added successfully!"
                    )
                else:
                    success_msg = f"Sales Invoice #{invoice.sales_invoice_no} created successfully (header only)!"
                
                print(success_msg)
                
                # Move challan entries to CustomerChallanMaster2 if pulled from challan
                from .models import CustomerChallanMaster, CustomerChallanMaster2
                moved_count = 0
                if products_data:
                    try:
                        for product_data in products:
                            challan_no = product_data.get('source_challan_no')
                            if challan_no and str(challan_no).strip():
                                challan_entries = CustomerChallanMaster.objects.filter(
                                    customer_challan_no=str(challan_no).strip(),
                                    product_id=product_data.get('productid'),
                                    product_batch_no=product_data.get('batch_no', '').strip()
                                )
                                for entry in challan_entries:
                                    CustomerChallanMaster2.objects.create(
                                        customer_challan_id=entry.customer_challan_id,
                                        customer_challan_no=entry.customer_challan_no,
                                        customer_name=entry.customer_name,
                                        product_id=entry.product_id,
                                        product_name=entry.product_name,
                                        product_company=entry.product_company,
                                        product_packing=entry.product_packing,
                                        product_batch_no=entry.product_batch_no,
                                        product_expiry=entry.product_expiry,
                                        product_mrp=entry.product_mrp,
                                        sale_rate=entry.sale_rate,
                                        sale_quantity=entry.sale_quantity,
                                        sale_discount=entry.sale_discount,
                                        sale_cgst=entry.sale_cgst,
                                        sale_sgst=entry.sale_sgst,
                                        sale_total_amount=entry.sale_total_amount,
                                        sales_entry_date=entry.sales_entry_date,
                                        rate_applied=entry.rate_applied
                                    )
                                    entry.delete()
                                    moved_count += 1
                    except Exception as e:
                        print(f"Error moving customer challan entry: {e}")
                
                if moved_count > 0:
                    print(f"Moved {moved_count} customer challan entries to CustomerChallanMaster2")
                
                messages.success(request, success_msg)
                # Redirect to invoice detail page after creating invoice
                return redirect('sales_invoice_detail', pk=invoice.sales_invoice_no)
            else:
                # Form validation failed
                print("Form validation failed")
                for field, errors in invoice_form.errors.items():
                    for error in errors:
                        messages.error(request, f"{field}: {error}")
                        
        except Exception as e:
            error_msg = f"Unexpected error: {str(e)}"
            print(error_msg)
            messages.error(request, error_msg)
            return redirect('add_sales_invoice_with_products')
    else:
        invoice_form = SalesInvoiceForm()
    
    # Get customers and products for dropdowns
    customers = CustomerMaster.objects.select_related().order_by('customer_name')
    products = ProductMaster.objects.only('productid', 'product_name', 'product_company').order_by('product_name')
    
    context = {
        'invoice_form': invoice_form,
        'customers': customers,
        'products': products,
        'preview_invoice_no': 'Will be generated based on series selection',
        'invoice_series': InvoiceSeries.objects.filter(is_active=True).order_by('series_name'),
        'current_fy': current_fy,
        'fy_start': fy_start.isoformat(),
        'fy_end': fy_end.isoformat(),
        'fy_start_label': fy_start.strftime('%d-%m-%Y'),
        'fy_end_label': fy_end.strftime('%d-%m-%Y'),
        'fy_label': f'FY {current_fy}-{str(current_fy + 1)[2:]}',
        'title': 'Add Sales Invoice with Products'
    }
    return render(request, 'sales/combined_sales_invoice_form.html', context)

@login_required
def add_sales_payment(request, invoice_id):
    invoice = get_object_or_404(SalesInvoiceMaster, sales_invoice_no=invoice_id)
    
    if request.method == 'POST':
        # Handle AJAX request
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            try:
                # Validate required fields
                payment_date = request.POST.get('sales_payment_date')
                payment_amount_str = request.POST.get('sales_payment_amount')
                payment_mode = request.POST.get('sales_payment_mode')
                payment_ref_no = request.POST.get('sales_payment_ref_no', '')
                
                if not payment_date:
                    return JsonResponse({
                        'success': False,
                        'error': 'Payment date is required'
                    })
                
                if not payment_amount_str:
                    return JsonResponse({
                        'success': False,
                        'error': 'Payment amount is required'
                    })
                
                if not payment_mode:
                    return JsonResponse({
                        'success': False,
                        'error': 'Payment mode is required'
                    })
                
                try:
                    payment_amount = float(payment_amount_str)
                except (ValueError, TypeError):
                    return JsonResponse({
                        'success': False,
                        'error': 'Invalid payment amount'
                    })
                
                if payment_amount <= 0:
                    return JsonResponse({
                        'success': False,
                        'error': 'Payment amount must be greater than 0'
                    })
                
                # Parse date
                from datetime import datetime
                try:
                    parsed_date = datetime.strptime(payment_date, '%Y-%m-%d').date()
                except ValueError:
                    return JsonResponse({
                        'success': False,
                        'error': 'Invalid date format'
                    })
                
                # Create payment with advance logic
                from .models import SalesInvoicePaid, CustomerAdvance, AdvanceLedger
                from decimal import Decimal, ROUND_HALF_UP
                from django.db import transaction as db_transaction

                with db_transaction.atomic():
                    customer = invoice.customerid
                    inv_paid = Decimal(str(invoice.sales_invoice_paid or 0))
                    inv_balance = Decimal(str(invoice.balance_due or 0))
                    pay_amount = Decimal(str(payment_amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    advance_used = Decimal('0')

                    # Step 1: Use existing customer advance first
                    for adv in list(CustomerAdvance.objects.filter(customer=customer, amount__gt=0).order_by('receipt_date')):
                        if inv_balance <= 0:
                            break
                        adv_amount = Decimal(str(adv.amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        apply_adv = min(adv_amount, inv_balance)
                        SalesInvoicePaid.objects.create(
                            sales_ip_invoice_no=invoice,
                            customer_advance=adv,
                            sales_payment_date=parsed_date,
                            sales_payment_amount=float(apply_adv),
                            sales_payment_mode='Customer Advance',
                            sales_payment_ref_no=adv.reference_no
                        )
                        AdvanceLedger.objects.create(
                            party_type='customer', customer=customer,
                            customer_advance=adv,
                            entry_type='adjusted', amount=float(apply_adv),
                            entry_date=parsed_date, invoice_ref=invoice.sales_invoice_no,
                            narration=f'Advance adjusted against Invoice {invoice.sales_invoice_no}'
                        )
                        inv_balance -= apply_adv
                        inv_paid += apply_adv
                        adv.amount = float(adv_amount - apply_adv)
                        adv.save()
                        advance_used += apply_adv

                    # Step 2: Apply new payment to remaining balance
                    if inv_balance > 0 and pay_amount > 0:
                        apply_cash = min(pay_amount, inv_balance)
                        SalesInvoicePaid.objects.create(
                            sales_ip_invoice_no=invoice,
                            sales_payment_date=parsed_date,
                            sales_payment_amount=float(apply_cash),
                            sales_payment_mode=payment_mode,
                            sales_payment_ref_no=payment_ref_no
                        )
                        inv_paid += apply_cash
                        inv_balance -= apply_cash
                        remaining = pay_amount - apply_cash
                    else:
                        remaining = pay_amount if inv_balance <= 0 else Decimal('0')

                    # Step 3: Save over-payment as customer advance
                    if remaining > 0:
                        advance = CustomerAdvance.objects.create(
                            customer=customer, amount=float(remaining),
                            receipt_date=parsed_date, receipt_mode=payment_mode,
                            reference_no=payment_ref_no,
                            narration=f'Advance from over-payment of Rs.{pay_amount}'
                        )
                        AdvanceLedger.objects.create(
                            party_type='customer', customer=customer,
                            customer_advance=advance,
                            entry_type='advance_in', amount=float(remaining),
                            entry_date=parsed_date,
                            narration=f'Advance received Rs.{remaining} (over-payment)'
                        )

                adv_msg = f' (Rs.{advance_used} from advance)' if advance_used > 0 else ''
                invoice.sales_invoice_paid = float(inv_paid)
                return JsonResponse({
                    'success': True,
                    'message': f'Payment of ₹{payment_amount:.2f} added successfully!{adv_msg}',
                    'new_balance': float(invoice.balance_due),
                    'new_paid_amount': float(invoice.sales_invoice_paid),
                    'invoice_total': float(invoice.sales_invoice_total)
                })
                
            except Exception as e:
                import traceback
                print(f"Sales payment error: {str(e)}")
                print(traceback.format_exc())
                return JsonResponse({
                    'success': False,
                    'error': f'Server error: {str(e)}'
                })
        
        # Handle regular form submission
        form = SalesPaymentForm(request.POST)
        if form.is_valid():
            payment = form.save(commit=False)
            payment.sales_ip_invoice_no = invoice
            if (
                (payment.sales_payment_mode or '').strip().lower() == 'customer advance'
                or payment.sales_payment_amount > invoice.balance_due + 0.005
            ):
                form.add_error(
                    'sales_payment_amount',
                    'Payment cannot exceed the invoice balance after return-credit adjustments.',
                )
            else:
                payment.save()
                messages.success(request, f"Payment of {payment.sales_payment_amount} added successfully!")
                return redirect('sales_invoice_detail', pk=invoice_id)
    else:
        initial_data = {'sales_payment_date': timezone.now().date()}
        form = SalesPaymentForm(initial=initial_data)
    
    context = {
        'form': form,
        'invoice': invoice,
        'balance': invoice.balance_due,
        'title': 'Add Sales Payment'
    }
    return render(request, 'sales/payment_form.html', context)

@login_required
def edit_sales_payment(request, invoice_id, payment_id):
    invoice = get_object_or_404(SalesInvoiceMaster, sales_invoice_no=invoice_id)
    payment = get_object_or_404(SalesInvoicePaid, sales_payment_id=payment_id, sales_ip_invoice_no=invoice_id)
    return_to_history = request.POST.get('return_to') == 'advance_history'
    if _is_customer_advance_payment(payment):
        messages.error(
            request,
            'Advance applications cannot be edited as cash payments. Delete the application to restore the advance first.',
        )
        if return_to_history:
            return redirect('customer_adv')
        return redirect('sales_invoice_detail', pk=invoice_id)
    
    original_amount = payment.sales_payment_amount
    
    if request.method == 'POST':
        form = SalesPaymentForm(request.POST, instance=payment)
        if form.is_valid():
            new_payment = form.save(commit=False)
            difference = new_payment.sales_payment_amount - original_amount
            if (
                (new_payment.sales_payment_mode or '').strip().lower() == 'customer advance'
                or new_payment.sales_payment_amount > invoice.balance_due + original_amount + 0.005
            ):
                form.add_error(
                    'sales_payment_amount',
                    'Payment cannot exceed the invoice balance after return-credit adjustments.',
                )
                if return_to_history:
                    messages.error(request, 'Payment cannot exceed the invoice balance after return-credit adjustments.')
                    return redirect('customer_adv')
            else:
                new_payment.save()
                invoice.sales_invoice_paid += difference
                invoice.save()
                messages.success(request, f"Payment updated successfully!")
                if return_to_history:
                    return redirect('customer_adv')
                return redirect('sales_invoice_detail', pk=invoice_id)
    else:
        form = SalesPaymentForm(instance=payment)

    if return_to_history and request.method == 'POST' and not form.is_valid():
        messages.error(request, form.errors.as_text())
        return redirect('customer_adv')
    
    context = {
        'form': form,
        'invoice': invoice,
        'payment': payment,
        'balance': invoice.balance_due + payment.sales_payment_amount,
        'is_edit': True,
        'title': 'Edit Sales Payment'
    }
    return render(request, 'sales/payment_form.html', context)

@login_required
def delete_sales_payment(request, invoice_id, payment_id):
    invoice = get_object_or_404(SalesInvoiceMaster, sales_invoice_no=invoice_id)
    payment = get_object_or_404(SalesInvoicePaid, sales_payment_id=payment_id, sales_ip_invoice_no=invoice_id)
    
    if request.method == 'POST':
        with transaction.atomic():
            if _is_customer_advance_payment(payment):
                _restore_customer_advance_payment(payment)
            payment.delete()
        
        messages.success(request, "Payment deleted successfully!")
        return redirect('sales_invoice_detail', pk=invoice_id)
    
    context = {
        'payment': payment,
        'invoice': invoice,
        'title': 'Delete Sales Payment'
    }
    return render(request, 'sales/payment_confirm_delete.html', context)

# Purchase Return views
@login_required
def purchase_return_list(request):
    returns = ReturnInvoiceMaster.objects.prefetch_related(
        'return_payments', 'credit_adjustments'
    ).order_by('-returninvoice_date')
    returns = apply_year_filter(returns, request, 'returninvoice_date')
    
    search_query = request.GET.get('search', '')
    if search_query:
        returns = returns.filter(
            Q(returninvoiceid__icontains=search_query) |
            Q(returnsupplierid__supplier_name__icontains=search_query)
        )
    
    # Filter by date range
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    if start_date and end_date:
        try:
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date, '%Y-%m-%d').date()
            returns = returns.filter(returninvoice_date__range=[start_date, end_date])
        except ValueError:
            messages.error(request, "Invalid date format. Please use YYYY-MM-DD.")
    
    paginator = Paginator(returns, 10)
    page_number = request.GET.get('page')
    returns_page = paginator.get_page(page_number)
    
    context = {
        'returns': returns_page,
        'search_query': search_query,
        'start_date': start_date if 'start_date' in locals() else '',
        'end_date': end_date if 'end_date' in locals() else '',
        'title': 'Purchase Returns'
    }
    return render(request, 'returns/purchase_return_list.html', context)

@login_required
def add_purchase_return(request):
    from datetime import datetime
    import json
    from django.db import transaction
    from .year_filter_utils import (
        get_current_financial_year,
        get_financial_year_dates,
        is_date_in_financial_year,
    )
    current_fy = int(request.session.get('selected_year', get_current_financial_year()))
    fy_start, fy_end = get_financial_year_dates(current_fy)
    
    # Generate unique preview return ID
    today = datetime.now().date()
    date_str = today.strftime('%Y%m%d')
    count = 1
    while True:
        preview_id = f'PR-{date_str}-{count:04d}'
        if not ReturnInvoiceMaster.objects.filter(returninvoiceid=preview_id).exists():
            break
        count += 1
    
    if request.method == 'POST':
        try:
            with transaction.atomic():
                form = PurchaseReturnInvoiceForm(request.POST)
                if form.is_valid():
                    if not is_date_in_financial_year(
                        form.cleaned_data.get('returninvoice_date'), current_fy
                    ):
                        form.add_error(
                            'returninvoice_date',
                            f'Return date must be within FY {current_fy}-{str(current_fy + 1)[2:]}.'
                        )

                if form.is_valid():
                    amount_received_selected = request.POST.get('amount_received') == 'on'
                    # Refund selection takes precedence; otherwise issue the default Debit Note.
                    credit_note_selected = not amount_received_selected
                    try:
                        requested_received = float(
                            request.POST.get('amount_received_value', 0) or 0
                        )
                    except (TypeError, ValueError):
                        requested_received = 0

                    return_total_for_validation = float(
                        form.cleaned_data.get('returninvoice_total') or 0
                    )
                    if amount_received_selected and requested_received <= 0:
                        form.add_error(None, 'Enter the amount received from the supplier.')
                    if (
                        amount_received_selected
                        and requested_received > return_total_for_validation + 0.005
                    ):
                        form.add_error(None, 'Amount received cannot exceed the return total.')
                    if not amount_received_selected:
                        requested_received = 0
                if form.is_valid():
                    # Create return invoice
                    if not request.POST.get('products_data'):
                        form.add_error(None, 'Please add at least one product to the purchase return.')
                        context = {
                            'form': form,
                            'preview_id': preview_id,
                            'suppliers': SupplierMaster.objects.all().order_by('supplier_name'),
                            'products': ProductMaster.objects.all().order_by('product_name'),
                            'current_fy': current_fy,
                            'fy_start': fy_start.isoformat(),
                            'fy_end': fy_end.isoformat(),
                            'fy_start_label': fy_start.strftime('%d-%m-%Y'),
                            'fy_end_label': fy_end.strftime('%d-%m-%Y'),
                            'fy_label': f'FY {current_fy}-{str(current_fy + 1)[2:]}',
                            'title': 'Add Purchase Return with Products'
                        }
                        return render(request, 'returns/purchase_return_form.html', context)
                    return_invoice = form.save(commit=False)
                    return_invoice.return_charges = float(request.POST.get('return_charges', 0) or 0)
                    return_invoice.whole_discount_amount = float(request.POST.get('whole_discount_amount', 0) or 0)
                    return_invoice.whole_discount_type = request.POST.get('whole_discount_type', 'percentage')
                    return_invoice.total_tax = float(request.POST.get('total_tax', 0) or 0)
                    
                    # Use user-provided return ID, or generate a fresh unique one
                    user_return_id = request.POST.get('return_id', '').strip()
                    if user_return_id:
                        if ReturnInvoiceMaster.objects.filter(returninvoiceid=user_return_id).exists():
                            messages.error(request, f'Return ID "{user_return_id}" already exists. Please use a different ID.')
                            context = {
                                'form': form,
                                'preview_id': preview_id,
                                'suppliers': SupplierMaster.objects.all().order_by('supplier_name'),
                                'products': ProductMaster.objects.all().order_by('product_name'),
                                'current_fy': current_fy,
                                'fy_start': fy_start.isoformat(),
                                'fy_end': fy_end.isoformat(),
                                'fy_start_label': fy_start.strftime('%d-%m-%Y'),
                                'fy_end_label': fy_end.strftime('%d-%m-%Y'),
                                'fy_label': f'FY {current_fy}-{str(current_fy + 1)[2:]}',
                                'title': 'Add Purchase Return with Products'
                            }
                            return render(request, 'returns/purchase_return_form.html', context)
                        final_return_id = user_return_id
                    else:
                        # Always generate a fresh unique ID at save time
                        _date_str = datetime.now().date().strftime('%Y%m%d')
                        _count = 1
                        while True:
                            final_return_id = f'PR-{_date_str}-{_count:04d}'
                            if not ReturnInvoiceMaster.objects.filter(returninvoiceid=final_return_id).exists():
                                break
                            _count += 1
                    
                    return_invoice.returninvoiceid = final_return_id
                    return_invoice.credit_note_issued = credit_note_selected
                    try:
                        return_invoice.returninvoice_paid = (
                            float(request.POST.get('amount_received_value', 0) or 0)
                            if amount_received_selected
                            else 0
                        )
                    except (TypeError, ValueError):
                        return_invoice.returninvoice_paid = 0
                    return_invoice.save()
                    
                    # Process products data
                    products_data = request.POST.get('products_data')
                    return_items_created = 0
                    
                    if products_data:
                        try:
                            products = json.loads(products_data)
                            
                            for product_data in products:
                                if not product_data.get('productid'):
                                    continue
                                    
                                try:
                                    product = ProductMaster.objects.get(productid=product_data['productid'])
                                except ProductMaster.DoesNotExist:
                                    messages.error(request, f"Product with ID {product_data['productid']} not found.")
                                    continue
                                
                                # Convert expiry date from MM-YYYY format to DateField
                                expiry_date = product_data.get('expiry', '')
                                if expiry_date:
                                    try:
                                        # Handle MM-YYYY format (from batch selection)
                                        if len(expiry_date) == 7 and expiry_date.count('-') == 1:
                                            month, year = expiry_date.split('-')
                                            expiry_formatted = datetime(int(year), int(month), 1).date()
                                        # Handle YYYY-MM-DD format
                                        elif len(expiry_date) == 10 and '-' in expiry_date:
                                            expiry_formatted = datetime.strptime(expiry_date, '%Y-%m-%d').date()
                                        else:
                                            expiry_formatted = datetime.strptime(expiry_date, '%Y-%m-%d').date()
                                    except (ValueError, TypeError):
                                        expiry_formatted = datetime.now().date()
                                else:
                                    expiry_formatted = datetime.now().date()
                                
                                # Calculate total amount
                                return_rate = float(product_data.get('return_rate', 0))
                                return_quantity = float(product_data.get('return_quantity', 0))
                                discount = float(product_data.get('discount', 0) or 0)
                                cgst = float(product_data.get('cgst', 2.5))
                                sgst = float(product_data.get('sgst', 2.5))
                                
                                subtotal = return_rate * return_quantity
                                discount_amount = subtotal * (discount / 100) if discount else 0
                                taxable_amount = subtotal - discount_amount
                                gst_amount = taxable_amount * (cgst + sgst) / 100
                                total_amount = taxable_amount + gst_amount
                                
                                # Create return item
                                return_item = ReturnPurchaseMaster.objects.create(
                                    returninvoiceid=return_invoice,
                                    returnproduct_supplierid=return_invoice.returnsupplierid,
                                    returnproductid=product,
                                    returnproduct_batch_no=product_data.get('batch_no', ''),
                                    returnproduct_expiry=expiry_formatted,
                                    returnproduct_MRP=float(product_data.get('mrp', 0)),
                                    returnproduct_purchase_rate=return_rate,
                                    returnproduct_quantity=return_quantity,
                                    returnproduct_discount=discount,
                                    returnproduct_free_qty=float(product_data.get('return_free_qty', 0)),
                                    returnproduct_cgst=cgst,
                                    returnproduct_sgst=sgst,
                                    returntotal_amount=total_amount,
                                    return_reason=product_data.get('reason', '')
                                )
                                
                                # STOCK UPDATE: Purchase return decreases stock
                                # Enhanced stock processing with better error handling
                                from .stock_manager import StockManager
                                try:
                                    stock_result = StockManager.process_purchase_return(return_item)
                                    
                                    if stock_result['success']:
                                        print(f"✅ Stock updated successfully: {stock_result['message']}")
                                        # Optional: Add success message for user feedback
                                        # messages.success(request, f"Stock updated: {stock_result['message']}")
                                    else:
                                        print(f"❌ Stock processing failed: {stock_result['message']}")
                                        
                                        # Handle different error types with appropriate user feedback
                                        if stock_result.get('error_type') == 'insufficient_stock':
                                            messages.error(request, f"Stock Error: {stock_result['message']}")
                                            # Could potentially prevent the return from being saved
                                        elif stock_result.get('error_type') == 'invalid_quantity':
                                            messages.error(request, f"Validation Error: {stock_result['message']}")
                                        else:
                                            messages.warning(request, f"Stock Warning: {stock_result['message']}")
                                            
                                except Exception as e:
                                    error_msg = f"Stock processing system error: {str(e)}"
                                    print(f"🔥 {error_msg}")
                                    messages.error(request, error_msg)
                                
                                return_items_created += 1
                            
                            # Update return invoice total
                            return_invoice.returninvoice_total, _ = _calculate_return_invoice_total(
                                products,
                                return_invoice.total_tax,
                                return_invoice.return_charges,
                                return_invoice.whole_discount_amount,
                                'flat',
                            )
                            return_invoice.save()
                            
                        except json.JSONDecodeError as e:
                            messages.error(request, f"Invalid products data format: {str(e)}")
                            return redirect('add_purchase_return')
                        except Exception as e:
                            messages.error(request, f"Error processing products: {str(e)}")
                            return redirect('add_purchase_return')
                    
                    if amount_received_selected:
                        try:
                            received_amount = float(
                                request.POST.get('amount_received_value', 0) or 0
                            )
                        except (TypeError, ValueError):
                            received_amount = 0
                        return_invoice.returninvoice_paid = received_amount
                        PurchaseReturnInvoicePaid.objects.create(
                            pr_ip_returninvoiceid=return_invoice,
                            pr_payment_date=return_invoice.returninvoice_date,
                            pr_payment_amount=received_amount,
                            pr_payment_mode='Cash',
                            pr_payment_ref_no=f'Refund for {return_invoice.returninvoiceid}',
                        )
                        return_invoice.save(update_fields=['returninvoice_paid'])

                    success_msg = f"Purchase Return #{return_invoice.returninvoiceid} with {return_items_created} products created successfully! Stock updated."
                    if amount_received_selected and return_invoice.credit_note_issued:
                        credit_note_amount = max(
                            0,
                            float(return_invoice.returninvoice_total or 0)
                            - float(return_invoice.returninvoice_paid or 0),
                        )
                        success_msg += (
                            f' Rs.{return_invoice.returninvoice_paid} refund received '
                            f'and Rs.{credit_note_amount:.2f} Purchase Return Debit Note issued.'
                        )
                    elif amount_received_selected:
                        success_msg += ' Refund marked as received.'
                    elif return_invoice.credit_note_issued:
                        success_msg += ' Purchase Return Debit Note issued and available for purchase adjustment.'
                    messages.success(request, success_msg)
                    return redirect('purchase_return_detail', pk=return_invoice.returninvoiceid)
                else:
                    for field, errors in form.errors.items():
                        for error in errors:
                            messages.error(request, f"{field}: {error}")
                            
        except Exception as e:
            messages.error(request, f"Unexpected error: {str(e)}")
            return redirect('add_purchase_return')
    else:
        form = PurchaseReturnInvoiceForm()
    
    # Get suppliers and products for dropdowns
    suppliers = SupplierMaster.objects.all().order_by('supplier_name')
    products = ProductMaster.objects.all().order_by('product_name')
    
    context = {
        'form': form,
        'preview_id': preview_id,
        'suppliers': suppliers,
        'products': products,
        'current_fy': current_fy,
        'fy_start': fy_start.isoformat(),
        'fy_end': fy_end.isoformat(),
        'fy_start_label': fy_start.strftime('%d-%m-%Y'),
        'fy_end_label': fy_end.strftime('%d-%m-%Y'),
        'fy_label': f'FY {current_fy}-{str(current_fy + 1)[2:]}',
        'title': 'Add Purchase Return with Products'
    }
    return render(request, 'returns/purchase_return_form.html', context)

@login_required
def purchase_return_detail(request, pk):
    return_invoice = get_object_or_404(ReturnInvoiceMaster, returninvoiceid=pk)
    return_items = ReturnPurchaseMaster.objects.filter(returninvoiceid=return_invoice)
    
    # Calculate totals
    items_total = return_items.aggregate(Sum('returntotal_amount'))['returntotal_amount__sum'] or 0
    product_wise_discount_total = 0
    taxable_amount_total = 0
    total_cgst_amount = 0
    total_sgst_amount = 0

    for item in return_items:
        rate = float(item.returnproduct_purchase_rate or 0)
        qty = float(item.returnproduct_quantity or 0)
        discount = float(item.returnproduct_discount or 0)
        cgst = float(item.returnproduct_cgst or 0)
        sgst = float(item.returnproduct_sgst or 0)

        base_amount = rate * qty
        discount_amount = base_amount * (discount / 100) if discount else 0
        taxable_amount = base_amount - discount_amount
        cgst_amount = taxable_amount * (cgst / 100)
        sgst_amount = taxable_amount * (sgst / 100)

        product_wise_discount_total += discount_amount
        taxable_amount_total += taxable_amount
        total_cgst_amount += cgst_amount
        total_sgst_amount += sgst_amount

    whole_discount_total = float(return_invoice.whole_discount_amount or 0)
    return_charges_total = float(return_invoice.return_charges or 0)
    total_tax_value = float(
        return_invoice.total_tax
        if return_invoice.total_tax is not None
        else total_cgst_amount + total_sgst_amount
    )
    credit_adjusted_amount = return_invoice.credit_adjustments.aggregate(
        total=Sum('amount')
    )['total'] or 0
    recorded_refunds = return_invoice.return_payments.aggregate(
        total=Sum('pr_payment_amount')
    )['total'] or 0
    refunded_amount = max(return_invoice.returninvoice_paid, recorded_refunds)
    
    # Get suppliers and products for edit modal
    suppliers = SupplierMaster.objects.all().order_by('supplier_name')
    products = ProductMaster.objects.all().order_by('product_name')
    
    context = {
        'return_invoice': return_invoice,
        'return_items': return_items,
        'items_total': items_total,
        'product_wise_discount_total': product_wise_discount_total,
        'taxable_amount_total': taxable_amount_total,
        'total_cgst_amount': total_cgst_amount,
        'total_sgst_amount': total_sgst_amount,
        'total_tax_value': total_tax_value,
        'total_tax_is_manual': abs(total_tax_value - (total_cgst_amount + total_sgst_amount)) > 0.005,
        'whole_discount_total': whole_discount_total,
        'return_charges_total': return_charges_total,
        'credit_adjusted_amount': credit_adjusted_amount,
        'refunded_amount': refunded_amount,
        'suppliers': suppliers,
        'products': products,
        'title': f'Purchase Return #{return_invoice.returninvoiceid}'
    }
    return render(request, 'returns/purchase_return_detail.html', context)


def _calculate_return_invoice_total(products, total_tax, charges, whole_discount_value, whole_discount_type):
    taxable_amount = 0
    calculated_tax = 0

    for product_data in products:
        rate = max(0, float(product_data.get('return_rate', 0) or 0))
        quantity = max(0, float(product_data.get('return_quantity', 0) or 0))
        discount = max(0, float(product_data.get('discount', 0) or 0))
        cgst = max(0, float(product_data.get('cgst', 2.5) or 0))
        sgst = max(0, float(product_data.get('sgst', 2.5) or 0))

        subtotal = rate * quantity
        discounted_amount = subtotal * (1 - min(discount, 100) / 100)
        taxable_amount += discounted_amount
        calculated_tax += discounted_amount * (cgst + sgst) / 100

    charges = max(0, float(charges or 0))
    discount_base = taxable_amount + calculated_tax + charges
    whole_discount_value = max(0, float(whole_discount_value or 0))
    if whole_discount_type == 'percentage':
        whole_discount_amount = min(discount_base, discount_base * whole_discount_value / 100)
    else:
        whole_discount_amount = min(discount_base, whole_discount_value)

    total = max(0, taxable_amount + max(0, float(total_tax or 0)) + charges - whole_discount_amount)
    return round(total, 2), whole_discount_amount


def _parse_return_settlement_values(
    data,
    total_amount,
    applied_credit,
    refund_label,
    credit_note_label,
):
    cent = Decimal('0.01')
    total = Decimal(str(total_amount or 0)).quantize(
        cent, rounding=ROUND_HALF_UP
    )
    applied = Decimal(str(applied_credit or 0)).quantize(
        cent, rounding=ROUND_HALF_UP
    )
    refund_selected = data.get('refund_selected') is True
    credit_note_selected = data.get('credit_note_issued') is True
    if refund_selected:
        try:
            refund_amount = Decimal(
                str(data.get('refund_amount', '0') or '0')
            ).quantize(cent, rounding=ROUND_HALF_UP)
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError(f'Enter a valid {refund_label.lower()} amount.')
        if not refund_amount.is_finite() or refund_amount <= 0:
            raise ValueError(f'Enter the {refund_label.lower()} amount.')
        if refund_amount > total + Decimal('0.005'):
            raise ValueError(
                f'{refund_label} cannot exceed the return total.'
            )
    else:
        refund_amount = Decimal('0.00')

    if applied > 0 and not credit_note_selected:
        raise ValueError(
            f'The {credit_note_label.lower()} cannot be cancelled after it has been applied.'
        )
    if refund_amount + applied > total + Decimal('0.005'):
        raise ValueError(
            'Return total cannot be less than the refund and credit already applied.'
        )
    if (
        refund_selected
        and credit_note_selected
        and refund_amount >= total - Decimal('0.005')
    ):
        raise ValueError(
            'Refund amount must leave a positive amount for the selected credit note.'
        )
    return refund_amount, credit_note_selected


def _sync_purchase_return_refund_payments(return_invoice, refund_amount):
    remaining = refund_amount
    payments = list(
        PurchaseReturnInvoicePaid.objects.select_for_update().filter(
            pr_ip_returninvoiceid=return_invoice
        ).order_by('pr_payment_date', 'pr_payment_id')
    )
    for payment in payments:
        existing_amount = Decimal(str(payment.pr_payment_amount or 0)).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
        allocated = min(existing_amount, remaining)
        if allocated <= 0:
            payment.delete()
        else:
            if allocated != existing_amount:
                payment.pr_payment_amount = float(allocated)
                payment.save(update_fields=['pr_payment_amount'])
            remaining -= allocated

    if remaining > Decimal('0.005'):
        PurchaseReturnInvoicePaid.objects.create(
            pr_ip_returninvoiceid=return_invoice,
            pr_payment_date=timezone.localdate(),
            pr_payment_amount=float(remaining),
            pr_payment_mode='Cash',
            pr_payment_ref_no=f'Refund for {return_invoice.returninvoiceid}',
        )
    return_invoice.returninvoice_paid = float(refund_amount)


def _sync_sales_return_refund_payments(return_invoice, refund_amount):
    remaining = refund_amount
    payments = list(
        ReturnSalesInvoicePaid.objects.select_for_update().filter(
            return_sales_ip_invoice_no=return_invoice
        ).order_by('return_sales_payment_date', 'return_sales_payment_id')
    )
    for payment in payments:
        existing_amount = Decimal(
            str(payment.return_sales_payment_amount or 0)
        ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        allocated = min(existing_amount, remaining)
        if allocated <= 0:
            payment.delete()
        else:
            if allocated != existing_amount:
                payment.return_sales_payment_amount = float(allocated)
                payment.save(update_fields=['return_sales_payment_amount'])
            remaining -= allocated

    if remaining > Decimal('0.005'):
        ReturnSalesInvoicePaid.objects.create(
            return_sales_ip_invoice_no=return_invoice,
            return_sales_payment_date=timezone.now(),
            return_sales_payment_amount=float(remaining),
            return_sales_payment_mode='Cash',
            return_sales_payment_ref_no='',
        )
    return_invoice.return_sales_invoice_paid = float(refund_amount)


@login_required
def update_purchase_return_settlement_api(request):
    if request.method != 'POST':
        return JsonResponse(
            {'success': False, 'error': 'Method not allowed'},
            status=405,
        )
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse(
            {'success': False, 'error': 'Invalid JSON data'},
            status=400,
        )
    return_id = data.get('return_id')
    if not return_id:
        return JsonResponse(
            {'success': False, 'error': 'Return ID is required.'},
            status=400,
        )

    try:
        with transaction.atomic():
            return_invoice = get_object_or_404(
                ReturnInvoiceMaster.objects.select_for_update(),
                returninvoiceid=return_id,
            )
            applied_credit = ReturnCreditAdjustment.objects.filter(
                return_invoice=return_invoice
            ).aggregate(total=Sum('amount'))['total'] or 0
            refund_amount, credit_note_selected = _parse_return_settlement_values(
                data,
                return_invoice.returninvoice_total,
                applied_credit,
                'Refund received from supplier',
                'Purchase Return Debit Note',
            )
            return_invoice.credit_note_issued = credit_note_selected
            _sync_purchase_return_refund_payments(
                return_invoice,
                refund_amount,
            )
            return_invoice.save(
                update_fields=['returninvoice_paid', 'credit_note_issued']
            )
    except ValueError as exc:
        return JsonResponse(
            {'success': False, 'error': str(exc)},
            status=400,
        )

    return JsonResponse({
        'success': True,
        'refund_received': f'{float(refund_amount):.2f}',
        'credit_note_issued': credit_note_selected,
        'credit_available': f'{float(return_invoice.balance_due):.2f}',
    })


@login_required
def edit_purchase_return(request, pk):
    return_invoice = get_object_or_404(ReturnInvoiceMaster, returninvoiceid=pk)
    
    if request.method == 'POST':
        if (
            ReturnCreditAdjustment.objects.filter(return_invoice=return_invoice).exists()
            or return_invoice.returninvoice_paid > 0
            or PurchaseReturnInvoicePaid.objects.filter(
                pr_ip_returninvoiceid=return_invoice
            ).exists()
        ):
            messages.error(
                request,
                'This purchase return already has a refund or credit settlement and cannot be edited.',
            )
            return redirect('purchase_return_detail', pk=pk)
        try:
            # Update basic return details
            return_invoice.returnsupplierid_id = request.POST.get('supplier_id')
            return_invoice.returninvoice_date = request.POST.get('return_date')
            return_invoice.return_charges = float(request.POST.get('return_charges', 0))
            
            # Process products data if provided
            products_data = request.POST.get('products_data')
            if products_data:
                try:
                    products = json.loads(products_data)
                    
                    # Clear existing return items
                    ReturnPurchaseMaster.objects.filter(returninvoiceid=return_invoice).delete()
                    
                    # Add updated products
                    total_items = 0
                    for product_data in products:
                        if not product_data.get('productid'):
                            continue
                            
                        try:
                            product = ProductMaster.objects.get(productid=product_data['productid'])
                        except ProductMaster.DoesNotExist:
                            continue
                        
                        # Calculate total amount
                        return_rate = float(product_data.get('return_rate', 0))
                        return_quantity = float(product_data.get('return_quantity', 0))
                        scheme = float(product_data.get('scheme', 0))
                        charges = float(product_data.get('charges', 0))
                        
                        subtotal = return_rate * return_quantity
                        after_scheme = subtotal - scheme
                        item_total = after_scheme + charges
                        
                        # Convert expiry date
                        expiry_date = product_data.get('expiry', '')
                        if expiry_date:
                            try:
                                if len(expiry_date) == 7 and expiry_date.count('-') == 1:
                                    month, year = expiry_date.split('-')
                                    expiry_formatted = datetime(int(year), int(month), 1).date()
                                else:
                                    expiry_formatted = datetime.strptime(expiry_date, '%Y-%m-%d').date()
                            except (ValueError, TypeError):
                                expiry_formatted = datetime.now().date()
                        else:
                            expiry_formatted = datetime.now().date()
                        
                        # Create return item
                        ReturnPurchaseMaster.objects.create(
                            returninvoiceid=return_invoice,
                            returnproduct_supplierid=return_invoice.returnsupplierid,
                            returnproductid=product,
                            returnproduct_batch_no=product_data.get('batch_no', ''),
                            returnproduct_expiry=expiry_formatted,
                            returnproduct_MRP=float(product_data.get('mrp', 0)),
                            returnproduct_purchase_rate=return_rate,
                            returnproduct_quantity=return_quantity,
                            returnproduct_scheme=scheme,
                            returnproduct_charges=charges,
                            returntotal_amount=item_total,
                            return_reason=product_data.get('reason', '')
                        )
                        
                        total_items += item_total
                    
                    # Update return invoice total
                    return_invoice.returninvoice_total = round(total_items + return_invoice.return_charges - (return_invoice.whole_discount_amount or 0), 2)
                    
                except json.JSONDecodeError:
                    pass
            
            return_invoice.save()
            
            messages.success(request, f'Purchase Return #{return_invoice.returninvoiceid} updated successfully!')
            return redirect('purchase_return_detail', pk=pk)
            
        except Exception as e:
            messages.error(request, f'Error updating purchase return: {str(e)}')
            return redirect('purchase_return_detail', pk=pk)
    
    # For GET request, redirect to detail page
    return redirect('purchase_return_detail', pk=pk)

@login_required
def update_purchase_return_api(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    
    try:
        data = json.loads(request.body)
        return_id = data.get('return_id')
        new_return_id = (data.get('new_return_id') or '').strip()
        products = data.get('products', [])
        return_charges = float(data.get('return_charges', 0) or 0)
        total_tax = float(data.get('total_tax', 0) or 0)
        whole_discount_type = data.get('whole_discount_type', 'percentage')
        whole_discount_input = float(data.get('whole_discount_amount', 0) or 0)
        if whole_discount_type not in {'flat', 'percentage'}:
            return JsonResponse({'success': False, 'error': 'Invalid whole discount type'}, status=400)
        calculated_total, whole_discount_amount = _calculate_return_invoice_total(
            products, total_tax, return_charges, whole_discount_input, whole_discount_type
        )
        
        return_invoice = get_object_or_404(ReturnInvoiceMaster, returninvoiceid=return_id)
        target_supplier_id = data.get('supplier_id') or return_invoice.returnsupplierid_id
        applied_credit = ReturnCreditAdjustment.objects.filter(
            return_invoice=return_invoice
        ).aggregate(total=Sum('amount'))['total'] or 0
        recorded_refunds = PurchaseReturnInvoicePaid.objects.filter(
            pr_ip_returninvoiceid=return_invoice
        ).aggregate(total=Sum('pr_payment_amount'))['total'] or 0
        settled_credit = max(
            float(return_invoice.returninvoice_paid or 0),
            float(recorded_refunds),
        ) + float(applied_credit)
        if calculated_total + 0.005 < settled_credit:
            return JsonResponse({
                'success': False,
                'error': 'Return total cannot be reduced below its refunded and adjusted amount.',
            }, status=400)
        has_settlements = (
            ReturnCreditAdjustment.objects.filter(return_invoice=return_invoice).exists()
            or float(return_invoice.returninvoice_paid or 0) > 0
            or PurchaseReturnInvoicePaid.objects.filter(
                pr_ip_returninvoiceid=return_invoice
            ).exists()
        )
        if has_settlements and str(target_supplier_id) != str(return_invoice.returnsupplierid_id):
            return JsonResponse({
                'success': False,
                'error': 'Supplier cannot be changed after this return has been refunded or adjusted.',
            }, status=400)
        
        # Handle Return ID rename
        if new_return_id and new_return_id != return_id:
            if ReturnInvoiceMaster.objects.filter(returninvoiceid=new_return_id).exists():
                return JsonResponse({'success': False, 'error': f'Return ID "{new_return_id}" already exists'})
            
            from django.db import connection
            # Disable FK checks OUTSIDE transaction so MySQL respects it
            with connection.cursor() as cursor:
                cursor.execute('SET FOREIGN_KEY_CHECKS=0;')
            try:
                with transaction.atomic():
                    new_invoice = ReturnInvoiceMaster.objects.create(
                        returninvoiceid=new_return_id,
                        returninvoice_date=data.get('return_date') or return_invoice.returninvoice_date,
                        returnsupplierid_id=data.get('supplier_id') or return_invoice.returnsupplierid_id,
                        return_charges=return_charges,
                        whole_discount_amount=whole_discount_amount,
                        whole_discount_type=whole_discount_type,
                        total_tax=total_tax,
                        returninvoice_total=calculated_total,
                        returninvoice_paid=return_invoice.returninvoice_paid,
                    )
                    ReturnPurchaseMaster.objects.filter(returninvoiceid=return_invoice).update(returninvoiceid=new_invoice)
                    PurchaseReturnInvoicePaid.objects.filter(pr_ip_returninvoiceid=return_invoice).update(pr_ip_returninvoiceid=new_invoice)
                    ReturnCreditAdjustment.objects.filter(
                        return_invoice=return_invoice
                    ).update(return_invoice=new_invoice)
                    return_invoice.delete()
                    
                    if products:
                        ReturnPurchaseMaster.objects.filter(returninvoiceid=new_invoice).delete()
                        _create_return_items(new_invoice, products)
                        new_invoice.save()
            finally:
                with connection.cursor() as cursor:
                    cursor.execute('SET FOREIGN_KEY_CHECKS=1;')
            
            return JsonResponse({'success': True, 'message': f'Purchase Return updated to #{new_return_id}!', 'new_return_id': new_return_id})
        
        # No ID change — normal update
        with transaction.atomic():
            return_invoice.returnsupplierid_id = data.get('supplier_id') or return_invoice.returnsupplierid_id
            return_invoice.returninvoice_date = data.get('return_date') or return_invoice.returninvoice_date
            return_invoice.return_charges = return_charges
            return_invoice.whole_discount_amount = whole_discount_amount
            return_invoice.whole_discount_type = whole_discount_type
            return_invoice.total_tax = total_tax

            ReturnPurchaseMaster.objects.filter(returninvoiceid=return_invoice).delete()
            _create_return_items(return_invoice, products)
            return_invoice.returninvoice_total = calculated_total
            return_invoice.save()
        
        return JsonResponse({'success': True, 'message': f'Purchase Return #{return_invoice.returninvoiceid} updated successfully!'})
        
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


def _create_return_items(return_invoice, products):
    """Helper to create ReturnPurchaseMaster items and return total amount."""
    total_items = 0
    for product_data in products:
        if not product_data.get('productid'):
            continue
        try:
            product = ProductMaster.objects.get(productid=product_data['productid'])
        except ProductMaster.DoesNotExist:
            continue
        return_rate = float(product_data.get('return_rate', 0))
        return_quantity = float(product_data.get('return_quantity', 1))
        discount = float(product_data.get('discount', 0) or 0)
        cgst = float(product_data.get('cgst', 2.5))
        sgst = float(product_data.get('sgst', 2.5))
        subtotal = return_rate * return_quantity
        discount_amount = subtotal * (discount / 100) if discount else 0
        taxable_amount = subtotal - discount_amount
        item_total = round(taxable_amount + (taxable_amount * cgst / 100) + (taxable_amount * sgst / 100), 2)
        expiry_date = product_data.get('expiry', '')
        if expiry_date:
            try:
                if len(expiry_date) == 7 and expiry_date.count('-') == 1:
                    month, year = expiry_date.split('-')
                    expiry_formatted = datetime(int(year), int(month), 1).date()
                else:
                    expiry_formatted = datetime.strptime(expiry_date, '%Y-%m-%d').date()
            except (ValueError, TypeError):
                expiry_formatted = datetime.now().date()
        else:
            expiry_formatted = datetime.now().date()
        ReturnPurchaseMaster.objects.create(
            returninvoiceid=return_invoice,
            returnproduct_supplierid=return_invoice.returnsupplierid,
            returnproductid=product,
            returnproduct_batch_no=product_data.get('batch_no', ''),
            returnproduct_expiry=expiry_formatted,
            returnproduct_MRP=float(product_data.get('mrp', 0)),
            returnproduct_purchase_rate=return_rate,
            returnproduct_quantity=return_quantity,
            returnproduct_discount=float(product_data.get('discount', 0) or 0),
            returnproduct_free_qty=float(product_data.get('return_free_qty', 0)),
            returnproduct_cgst=cgst,
            returnproduct_sgst=sgst,
            returntotal_amount=item_total,
            return_reason=product_data.get('reason', '')
        )
        total_items += item_total
    return total_items

@login_required
def delete_purchase_return(request, pk):
    if not request.user.user_type.lower() in ['admin']:
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('purchase_return_list')
    
    return_invoice = get_object_or_404(ReturnInvoiceMaster, returninvoiceid=pk)
    
    if request.method == 'POST':
        return_id = return_invoice.returninvoiceid  # Store ID before deletion
        try:
            with transaction.atomic():
                ReturnCreditAdjustment.objects.filter(
                    return_invoice=return_invoice
                ).delete()
                PurchaseReturnInvoicePaid.objects.filter(
                    pr_ip_returninvoiceid=return_invoice
                ).delete()
                return_invoice.returninvoice_paid = 0
                return_invoice.save(update_fields=['returninvoice_paid'])
                return_invoice.delete()
            messages.success(request, f"Purchase Return #{return_id} deleted successfully!")
        except Exception as e:
            messages.error(request, f"Cannot delete return. Error: {str(e)}")
        return redirect('purchase_return_list')
    
    context = {
        'return_invoice': return_invoice,
        'title': 'Delete Purchase Return'
    }
    return render(request, 'returns/purchase_return_confirm_delete.html', context)

@login_required
def add_purchase_return_item(request, return_id):
    return_invoice = get_object_or_404(ReturnInvoiceMaster, returninvoiceid=return_id)
    if (
        ReturnCreditAdjustment.objects.filter(return_invoice=return_invoice).exists()
        or return_invoice.returninvoice_paid > 0
        or PurchaseReturnInvoicePaid.objects.filter(
            pr_ip_returninvoiceid=return_invoice
        ).exists()
    ):
        messages.error(request, "Items cannot be changed after this return has been refunded or adjusted.")
        return redirect('purchase_return_detail', pk=return_id)
    
    if request.method == 'POST':
        form = PurchaseReturnForm(request.POST)
        if form.is_valid():
            return_item = form.save(commit=False)
            return_item.returninvoiceid = return_invoice
            return_item.returnproduct_supplierid = return_invoice.returnsupplierid
            
            # Calculate total amount
            return_item.returntotal_amount = return_item.returnproduct_purchase_rate * return_item.returnproduct_quantity
            return_item.save()
            
            # Update return invoice total
            total_items = ReturnPurchaseMaster.objects.filter(
                returninvoiceid=return_invoice
            ).aggregate(Sum('returntotal_amount'))['returntotal_amount__sum'] or 0
            
            return_invoice.returninvoice_total = round(total_items + return_invoice.return_charges - (return_invoice.whole_discount_amount or 0), 2)
            return_invoice.save()
            
            messages.success(request, f"Return item for {return_item.returnproductid.product_name} added successfully!")
            return redirect('purchase_return_detail', pk=return_id)
    else:
        form = PurchaseReturnForm()
    
    context = {
        'form': form,
        'return_invoice': return_invoice,
        'title': 'Add Return Item'
    }
    return render(request, 'returns/purchase_return_item_form.html', context)

@login_required
def edit_purchase_return_item(request, return_id, item_id):
    return_invoice = get_object_or_404(ReturnInvoiceMaster, returninvoiceid=return_id)
    return_item = get_object_or_404(ReturnPurchaseMaster, returnpurchaseid=item_id)
    if (
        ReturnCreditAdjustment.objects.filter(return_invoice=return_invoice).exists()
        or return_invoice.returninvoice_paid > 0
        or PurchaseReturnInvoicePaid.objects.filter(
            pr_ip_returninvoiceid=return_invoice
        ).exists()
    ):
        messages.error(request, "Items cannot be changed after this return has been refunded or adjusted.")
        return redirect('purchase_return_detail', pk=return_id)
    
    if return_item.returninvoiceid.returninvoiceid != return_invoice.returninvoiceid:
        messages.error(request, "This return item does not belong to the specified return.")
        return redirect('purchase_return_detail', pk=return_id)
    
    if request.method == 'POST':
        form = PurchaseReturnForm(request.POST, instance=return_item)
        if form.is_valid():
            return_item = form.save(commit=False)
            return_item.returntotal_amount = return_item.returnproduct_purchase_rate * return_item.returnproduct_quantity
            return_item.save()
            
            # Update return invoice total
            total_items = ReturnPurchaseMaster.objects.filter(
                returninvoiceid=return_invoice
            ).aggregate(Sum('returntotal_amount'))['returntotal_amount__sum'] or 0
            
            return_invoice.returninvoice_total = round(total_items + return_invoice.return_charges - (return_invoice.whole_discount_amount or 0), 2)
            return_invoice.save()
            
            messages.success(request, f"Return item for {return_item.returnproductid.product_name} updated successfully!")
            return redirect('purchase_return_detail', pk=return_id)
    else:
        form = PurchaseReturnForm(instance=return_item)
    
    context = {
        'form': form,
        'return_invoice': return_invoice,
        'return_item': return_item,
        'title': 'Edit Return Item',
        'is_edit': True
    }
    return render(request, 'returns/purchase_return_item_edit_form.html', context)

@login_required
def delete_purchase_return_item(request, return_id, item_id):
    return_invoice = get_object_or_404(ReturnInvoiceMaster, returninvoiceid=return_id)
    return_item = get_object_or_404(ReturnPurchaseMaster, returnpurchaseid=item_id)
    if (
        ReturnCreditAdjustment.objects.filter(return_invoice=return_invoice).exists()
        or return_invoice.returninvoice_paid > 0
        or PurchaseReturnInvoicePaid.objects.filter(
            pr_ip_returninvoiceid=return_invoice
        ).exists()
    ):
        messages.error(request, "Items cannot be changed after this return has been refunded or adjusted.")
        return redirect('purchase_return_detail', pk=return_id)
    
    if return_item.returninvoiceid.returninvoiceid != return_invoice.returninvoiceid:
        messages.error(request, "This return item does not belong to the specified return.")
        return redirect('purchase_return_detail', pk=return_id)
    
    if not request.user.user_type.lower() in ['admin']:
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('purchase_return_detail', pk=return_id)
    
    if request.method == 'POST':
        product_name = return_item.returnproductid.product_name if return_item.returnproductid else 'Unknown Product'
        try:
            return_item.delete()
            
            # Update return invoice total
            total_items = ReturnPurchaseMaster.objects.filter(
                returninvoiceid=return_invoice
            ).aggregate(Sum('returntotal_amount'))['returntotal_amount__sum'] or 0
            
            return_invoice.returninvoice_total = round(total_items + return_invoice.return_charges - (return_invoice.whole_discount_amount or 0), 2)
            return_invoice.save()
            
            messages.success(request, f"Purchase Return item for {product_name} deleted successfully!")
        except Exception as e:
            messages.error(request, f"Cannot delete return item. Error: {str(e)}")
        return redirect('purchase_return_detail', pk=return_id)
    
    context = {
        'return_invoice': return_invoice,
        'return_item': return_item,
        'title': 'Delete Return Item'
    }
    return render(request, 'returns/purchase_return_item_confirm_delete.html', context)

@login_required
def sales_return_list(request):
    returns = ReturnSalesInvoiceMaster.objects.all().order_by('-return_sales_invoice_date')
    returns = apply_year_filter(returns, request, 'return_sales_invoice_date')
    
    search_query = request.GET.get('search', '')
    if search_query:
        returns = returns.filter(
            Q(return_sales_invoice_no__icontains=search_query) |
            Q(return_sales_customerid__customer_name__icontains=search_query)
        )
    
    # Filter by date range
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    if start_date and end_date:
        try:
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date, '%Y-%m-%d').date()
            returns = returns.filter(return_sales_invoice_date__range=[start_date, end_date])
        except ValueError:
            messages.error(request, "Invalid date format. Please use YYYY-MM-DD.")
        
    paginator = Paginator(returns, 10)
    page_number = request.GET.get('page')
    returns_page = paginator.get_page(page_number)
    
    context = {
        'returns': returns_page,
        'search_query': search_query,
        'start_date': start_date if 'start_date' in locals() else '',
        'end_date': end_date if 'end_date' in locals() else '',
        'title': 'Sales Returns'
    }
    return render(request, 'returns/sales_return_list.html', context)

@login_required
def add_sales_return(request):
    from datetime import datetime
    import json
    from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
    from django.db import transaction
    from .year_filter_utils import get_current_financial_year, is_date_in_financial_year
    current_fy = request.session.get('selected_year', get_current_financial_year())
    
    def convert_date_format(date_str):
        """Convert DDMM format to YYYY-MM-DD format"""
        if not date_str:
            return datetime.now().date()
        
        # Handle YYYY-MM-DD format (already correct)
        if len(date_str) == 10 and '-' in date_str:
            try:
                return datetime.strptime(date_str, '%Y-%m-%d').date()
            except ValueError:
                pass
        
        # Handle DDMM format
        if len(date_str) == 4 and date_str.isdigit():
            day = int(date_str[:2])
            month = int(date_str[2:4])
            year = datetime.now().year
            try:
                return datetime(year, month, day).date()
            except ValueError:
                return datetime.now().date()
        
        # Handle DD/MM format
        if '/' in date_str and len(date_str.split('/')) == 2:
            try:
                day, month = date_str.split('/')
                year = datetime.now().year
                return datetime(year, int(month), int(day)).date()
            except ValueError:
                return datetime.now().date()
        
        # Default to current date if format is unrecognized
        return datetime.now().date()
    
    # Generate unique preview return ID
    today = datetime.now().date()
    date_str = today.strftime('%Y%m%d')
    _count = 1
    while True:
        preview_id = f'SR-{date_str}-{_count:04d}'
        if not ReturnSalesInvoiceMaster.objects.filter(return_sales_invoice_no=preview_id).exists():
            break
        _count += 1
    
    if request.method == 'POST':
        try:
            with transaction.atomic():
                # Convert date format
                return_date_str = request.POST.get('return_sales_invoice_date')
                return_date = convert_date_format(return_date_str)
                if not is_date_in_financial_year(return_date, current_fy):
                    messages.error(
                        request,
                        f'Sales return date must be within FY {current_fy}-{str(current_fy + 1)[2:]}.',
                    )
                    return redirect('add_sales_return')
                
                # Get charges and whole-discount/tax values for persistence
                additional_charges = float(request.POST.get('return_sales_charges', 0) or 0)
                transport_charges = float(request.POST.get('transport_charges', 0) or 0)
                whole_discount_amount = float(request.POST.get('whole_discount_amount', 0) or 0)
                whole_discount_type = request.POST.get('whole_discount_type', 'percentage')
                total_tax = float(request.POST.get('total_tax', 0) or 0)
                
                # Use user-provided return ID, or generate a fresh unique one
                user_return_id = request.POST.get('return_id', '').strip()
                if user_return_id:
                    if ReturnSalesInvoiceMaster.objects.filter(return_sales_invoice_no=user_return_id).exists():
                        messages.error(request, f'Return ID "{user_return_id}" already exists. Please use a different ID.')
                        context = {
                            'preview_id': preview_id,
                            'customers': CustomerMaster.objects.all().order_by('customer_name'),
                            'products': ProductMaster.objects.all().order_by('product_name'),
                            'current_fy': current_fy,
                            'title': 'Add Sales Return with Products'
                        }
                        return render(request, 'returns/sales_return_form.html', context)
                    final_return_id = user_return_id
                else:
                    # Always generate a fresh unique ID at save time
                    _date_str = datetime.now().date().strftime('%Y%m%d')
                    _c = 1
                    while True:
                        final_return_id = f'SR-{_date_str}-{_c:04d}'
                        if not ReturnSalesInvoiceMaster.objects.filter(return_sales_invoice_no=final_return_id).exists():
                            break
                        _c += 1

                products_data = request.POST.get('products_data')
                if not products_data:
                    raise ValueError('Please add at least one product to the sales return.')
                
                # Create return invoice
                refund_selected = request.POST.get('amount_refunded') == 'on'
                credit_note_selected = not refund_selected
                return_invoice = ReturnSalesInvoiceMaster.objects.create(
                    return_sales_invoice_no=final_return_id,
                    return_sales_invoice_date=return_date,
                    return_sales_customerid_id=request.POST.get('return_sales_customerid'),
                    return_sales_charges=additional_charges,
                    transport_charges=transport_charges,
                    whole_discount_amount=whole_discount_amount,
                    whole_discount_type=whole_discount_type,
                    total_tax=total_tax,
                    return_sales_invoice_total=0,  # Will be calculated
                    return_sales_invoice_paid=0,
                    credit_note_issued=credit_note_selected,
                )
                
                # Process products data
                products_data = request.POST.get('products_data')
                return_items_created = 0
                
                if products_data:
                    try:
                        products = json.loads(products_data)
                        
                        for product_data in products:
                            if not product_data.get('productid'):
                                continue
                                
                            try:
                                product = ProductMaster.objects.get(productid=product_data['productid'])
                            except ProductMaster.DoesNotExist:
                                messages.error(request, f"Product with ID {product_data['productid']} not found.")
                                continue
                            
                            # Calculate total amount
                            return_rate = float(product_data.get('return_rate', 0))
                            return_quantity = float(product_data.get('return_quantity', 0))
                            discount = float(product_data.get('discount', 0))
                            cgst = float(product_data.get('cgst', 2.5))
                            sgst = float(product_data.get('sgst', 2.5))
                            
                            base_price = return_rate * return_quantity
                            discounted_amount = base_price * (1 - (discount / 100)) if discount else base_price
                            item_total = discounted_amount + (discounted_amount * (cgst + sgst) / 100)
                            
                            # Convert expiry date format
                            expiry_date = product_data.get('expiry', '')
                            if expiry_date:
                                try:
                                    # If it's already in YYYY-MM-DD format, keep it
                                    if len(expiry_date) == 10 and '-' in expiry_date:
                                        expiry_formatted = expiry_date
                                    # If it's in MM-YYYY format, keep it as is (this is the expected format)
                                    elif len(expiry_date) == 7 and '-' in expiry_date:
                                        expiry_formatted = expiry_date
                                    else:
                                        # For other formats, try to convert but preserve MM-YYYY if possible
                                        converted_date = convert_date_format(expiry_date)
                                        expiry_formatted = converted_date.strftime('%Y-%m-%d')
                                except:
                                    expiry_formatted = expiry_date
                            else:
                                expiry_formatted = ''
                            
                            # Create return item
                            return_item = ReturnSalesMaster.objects.create(
                                return_sales_invoice_no=return_invoice,
                                return_customerid=return_invoice.return_sales_customerid,
                                return_productid=product,
                                return_product_name=product.product_name,
                                return_product_company=product.product_company,
                                return_product_packing=product.product_packing,
                                return_product_batch_no=product_data.get('batch_no', ''),
                                return_product_expiry=expiry_formatted,
                                return_product_MRP=float(product_data.get('mrp', 0)),
                                return_sale_rate=return_rate,
                                return_sale_quantity=return_quantity,
                                return_sale_free_qty=float(product_data.get('return_free_qty', 0)),
                                return_sale_discount=discount,
                                return_sale_calculation_mode='percentage',
                                return_sale_cgst=cgst,
                                return_sale_sgst=sgst,
                                return_sale_total_amount=item_total,
                                return_reason=product_data.get('return_reason', '')
                            )
                            
                            # STOCK UPDATE: Sales return increases stock
                            # Enhanced stock processing with better error handling
                            from .stock_manager import StockManager
                            try:
                                stock_result = StockManager.process_sales_return(return_item)
                                
                                if stock_result['success']:
                                    print(f"✅ Stock updated successfully: {stock_result['message']}")
                                    # Optional: Add success message for user feedback
                                    # messages.success(request, f"Stock updated: {stock_result['message']}")
                                else:
                                    print(f"❌ Stock processing failed: {stock_result['message']}")
                                    
                                    # Handle different error types with appropriate user feedback
                                    if stock_result.get('error_type') == 'batch_not_found':
                                        messages.error(request, f"Batch Error: {stock_result['message']}")
                                    elif stock_result.get('error_type') == 'invalid_quantity':
                                        messages.error(request, f"Validation Error: {stock_result['message']}")
                                    else:
                                        messages.warning(request, f"Stock Warning: {stock_result['message']}")
                                        
                            except Exception as e:
                                error_msg = f"Stock processing system error: {str(e)}"
                                print(f"🔥 {error_msg}")
                                messages.error(request, error_msg)
                            
                            return_items_created += 1
                        
                        # Update return invoice total (products + additional charges + transport charges - whole discount)
                        return_invoice.return_sales_invoice_total, _ = _calculate_return_invoice_total(
                            products,
                            return_invoice.total_tax,
                            return_invoice.return_sales_charges + return_invoice.transport_charges,
                            return_invoice.whole_discount_amount,
                            whole_discount_type,
                        )
                        return_total = Decimal(str(
                            return_invoice.return_sales_invoice_total or 0
                        )).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        try:
                            refund_amount = Decimal(
                                request.POST.get('amount_refunded_value', '0') or '0'
                            ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        except (InvalidOperation, TypeError, ValueError):
                            raise ValueError('Enter a valid customer refund amount.')
                        if not refund_selected:
                            refund_amount = Decimal('0.00')
                        elif refund_amount <= 0:
                            raise ValueError('Enter the amount refunded to the customer.')
                        if refund_amount < 0 or refund_amount > return_total:
                            raise ValueError('Customer refund cannot exceed the sales return total.')
                        if refund_amount > 0:
                            refund_date = timezone.make_aware(
                                datetime.combine(return_date, datetime.min.time())
                            )
                            ReturnSalesInvoicePaid.objects.create(
                                return_sales_ip_invoice_no=return_invoice,
                                return_sales_payment_date=refund_date,
                                return_sales_payment_amount=float(refund_amount),
                                return_sales_payment_mode='Cash',
                                return_sales_payment_ref_no='',
                            )
                            return_invoice.return_sales_invoice_paid = float(refund_amount)
                        return_invoice.save()
                        
                    except json.JSONDecodeError as e:
                        messages.error(request, f"Invalid products data format: {str(e)}")
                        return redirect('add_sales_return')
                    except Exception as e:
                        messages.error(request, f"Error processing products: {str(e)}")
                        return redirect('add_sales_return')
                
                success_msg = f"Sales Return #{return_invoice.return_sales_invoice_no} with {return_items_created} products created successfully! Stock updated."
                messages.success(request, success_msg)
                return redirect('sales_return_detail', pk=return_invoice.return_sales_invoice_no)
            
        except Exception as e:
            messages.error(request, f"Unexpected error: {str(e)}")
            return redirect('add_sales_return')
    
    # Get customers and products for dropdowns
    customers = CustomerMaster.objects.all().order_by('customer_name')
    products = ProductMaster.objects.all().order_by('product_name')
    
    context = {
        'preview_id': preview_id,
        'customers': customers,
        'products': products,
        'current_fy': current_fy,
        'title': 'Add Sales Return with Products'
    }
    return render(request, 'returns/sales_return_form.html', context)

@login_required
def sales_return_detail(request, pk):
    return_invoice = get_object_or_404(ReturnSalesInvoiceMaster, return_sales_invoice_no=pk)
    return_items = ReturnSalesMaster.objects.filter(return_sales_invoice_no=return_invoice)
    payments = ReturnSalesInvoicePaid.objects.filter(return_sales_ip_invoice_no=return_invoice)
    
    # Calculate totals
    items_total = return_items.aggregate(Sum('return_sale_total_amount'))['return_sale_total_amount__sum'] or 0
    product_wise_discount_total = 0
    taxable_amount_total = 0
    total_cgst_amount = 0
    total_sgst_amount = 0

    for item in return_items:
        rate = float(item.return_sale_rate or 0)
        qty = float(item.return_sale_quantity or 0)
        discount = float(item.return_sale_discount or 0)
        cgst = float(item.return_sale_cgst or 0)
        sgst = float(item.return_sale_sgst or 0)

        base_amount = rate * qty
        discount_amount = base_amount * (discount / 100) if discount else 0
        taxable_amount = base_amount - discount_amount
        cgst_amount = taxable_amount * (cgst / 100)
        sgst_amount = taxable_amount * (sgst / 100)

        product_wise_discount_total += discount_amount
        taxable_amount_total += taxable_amount
        total_cgst_amount += cgst_amount
        total_sgst_amount += sgst_amount

    whole_discount_total = float(return_invoice.whole_discount_amount or 0)
    charges_total = float(return_invoice.return_sales_charges or 0) + float(return_invoice.transport_charges or 0)
    credit_adjusted_amount = return_invoice.credit_adjustments.aggregate(
        total=Sum('amount')
    )['total'] or 0
    total_tax_value = float(
        return_invoice.total_tax
        if return_invoice.total_tax is not None
        else total_cgst_amount + total_sgst_amount
    )
    
    # Get customers and products for edit modal
    customers = CustomerMaster.objects.all().order_by('customer_name')
    products = ProductMaster.objects.all().order_by('product_name')
    
    context = {
        'return_invoice': return_invoice,
        'return_items': return_items,
        'payments': payments,
        'items_total': items_total,
        'product_wise_discount_total': product_wise_discount_total,
        'taxable_amount_total': taxable_amount_total,
        'total_cgst_amount': total_cgst_amount,
        'total_sgst_amount': total_sgst_amount,
        'total_tax_value': total_tax_value,
        'total_tax_is_manual': abs(total_tax_value - (total_cgst_amount + total_sgst_amount)) > 0.005,
        'whole_discount_total': whole_discount_total,
        'charges_total': charges_total,
        'credit_adjusted_amount': credit_adjusted_amount,
        'customers': customers,
        'products': products,
        'title': f'Sales Return #{return_invoice.return_sales_invoice_no}'
    }
    return render(request, 'returns/sales_return_detail.html', context)

@login_required
def delete_sales_return(request, pk):
    if not request.user.user_type.lower() in ['admin']:
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('sales_return_list')
    
    return_invoice = get_object_or_404(ReturnSalesInvoiceMaster, return_sales_invoice_no=pk)
    if return_invoice.refund_received > 0.01 or return_invoice.credit_adjustments.exists():
        messages.error(
            request,
            'A refunded or adjusted sales return cannot be deleted. Reverse its refund or invoice adjustment first.',
        )
        return redirect('sales_return_list')
    
    if request.method == 'POST':
        return_id = return_invoice.return_sales_invoice_no  # Store ID before deletion
        try:
            return_invoice.delete()
            messages.success(request, f"Sales Return #{return_id} deleted successfully!")
        except Exception as e:
            messages.error(request, f"Cannot delete return. Error: {str(e)}")
        return redirect('sales_return_list')
    
    context = {
        'return_invoice': return_invoice,
        'title': 'Delete Sales Return'
    }
    return render(request, 'returns/sales_return_confirm_delete.html', context)

@login_required
def add_sales_return_item(request, return_id):
    return_invoice = get_object_or_404(ReturnSalesInvoiceMaster, return_sales_invoice_no=return_id)
    if return_invoice.refund_received > 0.01 or return_invoice.credit_adjustments.exists():
        messages.error(request, "Items cannot be added after a refund or return credit has been applied.")
        return redirect('sales_return_detail', pk=return_id)
    
    if request.method == 'POST':
        form = SalesReturnForm(request.POST)
        if form.is_valid():
            return_item = form.save(commit=False)
            return_item.return_sales_invoice_no = return_invoice
            return_item.return_customerid = return_invoice.return_sales_customerid
            
            # Get product details
            product = return_item.return_productid
            return_item.return_product_name = product.product_name
            return_item.return_product_company = product.product_company
            return_item.return_product_packing = product.product_packing
            
            # Calculate total amount
            base_price = return_item.return_sale_rate * return_item.return_sale_quantity
            
            # Product-wise discount is percentage-based only
            discounted_amount = base_price * (1 - (return_item.return_sale_discount / 100))
            return_item.return_sale_calculation_mode = 'percentage'
            
            # Add GST
            return_item.return_sale_total_amount = discounted_amount * (1 + (return_item.return_sale_igst / 100))
            return_item.save()
            
            # Update return invoice total
            total_items = ReturnSalesMaster.objects.filter(
                return_sales_invoice_no=return_invoice
            ).aggregate(Sum('return_sale_total_amount'))['return_sale_total_amount__sum'] or 0
            
            return_invoice.return_sales_invoice_total = round(
                total_items + return_invoice.return_sales_charges + (return_invoice.transport_charges or 0) - (return_invoice.whole_discount_amount or 0),
                2,
            )
            return_invoice.save()
            
            messages.success(request, f"Return item for {return_item.return_product_name} added successfully!")
            return redirect('sales_return_detail', pk=return_id)
    else:
        form = SalesReturnForm()
    
    context = {
        'form': form,
        'return_invoice': return_invoice,
        'title': 'Add Return Item'
    }
    return render(request, 'returns/sales_return_item_form.html', context)

@login_required
def edit_sales_return_item(request, return_id, item_id):
    return_invoice = get_object_or_404(ReturnSalesInvoiceMaster, return_sales_invoice_no=return_id)
    return_item = get_object_or_404(ReturnSalesMaster, return_sales_id=item_id)
    
    if return_item.return_sales_invoice_no.return_sales_invoice_no != return_invoice.return_sales_invoice_no:
        messages.error(request, "This return item does not belong to the specified return.")
        return redirect('sales_return_detail', pk=return_id)
    if return_invoice.refund_received > 0.01 or return_invoice.credit_adjustments.exists():
        messages.error(request, "Items cannot be edited after a refund or return credit has been applied.")
        return redirect('sales_return_detail', pk=return_id)
    
    if request.method == 'POST':
        form = SalesReturnForm(request.POST, instance=return_item)
        if form.is_valid():
            return_item = form.save(commit=False)
            
            # Get product details
            product = return_item.return_productid
            return_item.return_product_name = product.product_name
            return_item.return_product_company = product.product_company
            return_item.return_product_packing = product.product_packing
            
            # Calculate total amount
            base_price = return_item.return_sale_rate * return_item.return_sale_quantity
            
            # Product-wise discount is percentage-based only
            discounted_amount = base_price * (1 - (return_item.return_sale_discount / 100))
            return_item.return_sale_calculation_mode = 'percentage'
            
            # Add GST
            return_item.return_sale_total_amount = discounted_amount * (1 + (return_item.return_sale_igst / 100))
            return_item.save()
            
            # Update return invoice total
            total_items = ReturnSalesMaster.objects.filter(
                return_sales_invoice_no=return_invoice
            ).aggregate(Sum('return_sale_total_amount'))['return_sale_total_amount__sum'] or 0
            
            return_invoice.return_sales_invoice_total = round(
                total_items + return_invoice.return_sales_charges + (return_invoice.transport_charges or 0) - (return_invoice.whole_discount_amount or 0),
                2,
            )
            return_invoice.save()
            
            messages.success(request, f"Return item for {return_item.return_product_name} updated successfully!")
            return redirect('sales_return_detail', pk=return_id)
    else:
        form = SalesReturnForm(instance=return_item)
    
    context = {
        'form': form,
        'return_invoice': return_invoice,
        'return_item': return_item,
        'title': 'Edit Return Item',
        'is_edit': True
    }
    return render(request, 'returns/sales_return_item_edit_form.html', context)

@login_required
def delete_sales_return_item(request, return_id, item_id):
    return_invoice = get_object_or_404(ReturnSalesInvoiceMaster, return_sales_invoice_no=return_id)
    return_item = get_object_or_404(ReturnSalesMaster, return_sales_id=item_id)
    
    if return_item.return_sales_invoice_no.return_sales_invoice_no != return_invoice.return_sales_invoice_no:
        messages.error(request, "This return item does not belong to the specified return.")
        return redirect('sales_return_detail', pk=return_id)
    
    if not request.user.user_type.lower() in ['admin']:
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('sales_return_detail', pk=return_id)
    if return_invoice.refund_received > 0.01 or return_invoice.credit_adjustments.exists():
        messages.error(request, "Items cannot be deleted after a refund or return credit has been applied.")
        return redirect('sales_return_detail', pk=return_id)
    
    if request.method == 'POST':
        product_name = return_item.return_product_name or 'Unknown Product'
        try:
            return_item.delete()
            
            # Update return invoice total
            total_items = ReturnSalesMaster.objects.filter(
                return_sales_invoice_no=return_invoice
            ).aggregate(Sum('return_sale_total_amount'))['return_sale_total_amount__sum'] or 0
            
            return_invoice.return_sales_invoice_total = round(
                total_items + return_invoice.return_sales_charges + (return_invoice.transport_charges or 0) - (return_invoice.whole_discount_amount or 0),
                2,
            )
            return_invoice.save()
            
            messages.success(request, f"Sales Return item for {product_name} deleted successfully!")
        except Exception as e:
            messages.error(request, f"Cannot delete return item. Error: {str(e)}")
        return redirect('sales_return_detail', pk=return_id)
    
    context = {
        'return_invoice': return_invoice,
        'return_item': return_item,
        'title': 'Delete Return Item'
    }
    return render(request, 'returns/sales_return_item_confirm_delete.html', context)

@login_required
def get_sales_invoices_for_customer(request):
    customer_id = request.GET.get('customer_id')
    if not customer_id:
        return JsonResponse({'error': 'Customer ID is required'}, status=400)
    
    invoices = SalesInvoiceMaster.objects.filter(customerid=customer_id).order_by('-sales_invoice_date')
    invoice_list = [{'id': inv.sales_invoice_no, 'text': f"{inv.sales_invoice_no} - {inv.sales_invoice_date}"} for inv in invoices]
    
    return JsonResponse(invoice_list, safe=False)

@login_required
def get_sales_invoice_items(request):
    sales_invoice_no = request.GET.get('sales_invoice_no')
    if not sales_invoice_no:
        return JsonResponse({'error': 'Sales Invoice No is required'}, status=400)
        
    sales_items = SalesMaster.objects.filter(sales_invoice_no=sales_invoice_no)
    items_list = []
    for item in sales_items:
        items_list.append({
            'id': item.id,
            'product_name': item.product_name,
            'product_batch_no': item.product_batch_no,
            'sale_quantity': item.sale_quantity,
            'sale_rate': item.sale_rate,
            'sale_total_amount': item.sale_total_amount,
        })
        
    return JsonResponse(items_list, safe=False)

@login_required
def add_invoice_series(request):
    if request.method == 'POST':
        series_name = request.POST.get('series_name', '').strip().upper()
        
        if not series_name:
            return JsonResponse({'success': False, 'error': 'Series name is required'})
        
        if len(series_name) > 10:
            return JsonResponse({'success': False, 'error': 'Series name must be 10 characters or less'})
        
        try:
            # Check if series already exists
            if InvoiceSeries.objects.filter(series_name=series_name).exists():
                return JsonResponse({'success': False, 'error': 'Series already exists'})
            
            # Create new series
            series = InvoiceSeries.objects.create(
                series_name=series_name,
                series_prefix=series_name,
                current_number=1,
                is_active=True
            )
            
            return JsonResponse({
                'success': True,
                'series_id': series.series_id,
                'series_name': series.series_name,
                'message': f'Series "{series_name}" added successfully!'
            })
            
        except Exception as e:
            return JsonResponse({'success': False, 'error': str(e)})
    
    return JsonResponse({'success': False, 'error': 'Invalid request method'})

@login_required
def print_purchase_receipt(request, invoice_id):
    """Print purchase receipt in landscape format with pharmacy and supplier details"""
    from collections import defaultdict
    
    invoice = get_object_or_404(InvoiceMaster, invoiceid=invoice_id)
    purchases = PurchaseMaster.objects.filter(product_invoiceid=invoice_id).order_by('source_challan_date', 'productid')
    
    # Group products by challan date
    challan_groups = defaultdict(list)
    no_challan_products = []
    
    global_counter = 1
    for purchase in purchases:
        purchase.global_counter = global_counter
        global_counter += 1
        
        if purchase.source_challan_date:
            challan_groups[purchase.source_challan_date].append(purchase)
        else:
            no_challan_products.append(purchase)
    
    # Sort challan dates
    sorted_challan_dates = sorted(challan_groups.keys())
    
    # Calculate total
    purchases_total = purchases.aggregate(total=Sum('total_amount'))['total'] or 0
    
    # Get pharmacy details
    pharmacy = None
    try:
        pharmacy = Pharmacy_Details.objects.first()
    except Pharmacy_Details.DoesNotExist:
        pharmacy = None
    
    context = {
        'invoice': invoice,
        'challan_groups': dict(challan_groups),
        'sorted_challan_dates': sorted_challan_dates,
        'no_challan_products': no_challan_products,
        'purchases_total': purchases_total,
        'pharmacy': pharmacy,
        'title': f'Purchase Receipt - Invoice #{invoice.invoice_no}'
    }
    return render(request, 'purchases/pharmacy_purchase_receipt.html', context)

@login_required
def print_sales_receipt(request, invoice_id):
    """Print sales receipt with pagination (7 products per page) and challan grouping"""
    invoice = get_object_or_404(SalesInvoiceMaster, sales_invoice_no=invoice_id)
    sales = SalesMaster.objects.filter(sales_invoice_no=invoice_id).order_by('source_challan_date', 'source_challan_no')
    
    # Group products by challan
    from collections import OrderedDict
    challan_groups = OrderedDict()
    regular_products = []
    
    for sale in sales:
        if sale.source_challan_no:
            key = (sale.source_challan_no, sale.source_challan_date)
            if key not in challan_groups:
                challan_groups[key] = []
            challan_groups[key].append(sale)
        else:
            regular_products.append(sale)
    
    # Add global counter
    counter = 1
    for sale in sales:
        sale.global_counter = counter
        counter += 1
    
    # Calculate totals with discount breakdown
    sales_total = sales.aggregate(total=Sum('sale_total_amount'))['total'] or 0

    subtotal_before_discount = 0.0
    total_discount_amount = 0.0
    total_cgst_amount = 0.0
    total_sgst_amount = 0.0

    for sale in sales:
        base = sale.sale_rate * sale.sale_quantity
        if sale.sale_calculation_mode == 'percentage':
            disc_amt = base * (sale.sale_discount / 100)
        else:
            disc_amt = sale.sale_discount
        after_disc = base - disc_amt
        subtotal_before_discount += base
        total_discount_amount += disc_amt
        total_cgst_amount += after_disc * (sale.sale_cgst / 100)
        total_sgst_amount += after_disc * (sale.sale_sgst / 100)

    taxable_amount = subtotal_before_discount - total_discount_amount

    # Get pharmacy details
    pharmacy = None
    try:
        pharmacy = Pharmacy_Details.objects.first()
    except Pharmacy_Details.DoesNotExist:
        pharmacy = None

    context = {
        'invoice': invoice,
        'sales': sales,
        'challan_groups': challan_groups,
        'regular_products': regular_products,
        'sales_total': sales_total,
        'subtotal_before_discount': subtotal_before_discount,
        'total_discount_amount': total_discount_amount,
        'taxable_amount': taxable_amount,
        'total_cgst_amount': total_cgst_amount,
        'total_sgst_amount': total_sgst_amount,
        'pharmacy': pharmacy,
        'title': f'Sales Receipt - Invoice #{invoice.sales_invoice_no}'
    }
    return render(request, 'sales/pharmacy_sales_receipt.html', context)



@login_required
def get_invoice_series(request):
    try:
        series_list = InvoiceSeries.objects.filter(is_active=True).order_by('series_name')
        series_data = [{
            'series_id': series.series_id,
            'series_name': series.series_name,
            'current_number': series.current_number
        } for series in series_list]
        
        return JsonResponse({'success': True, 'series': series_data})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})

@login_required
def get_next_invoice_number(request):
    series_id = request.GET.get('series_id')
    fy_year = request.GET.get('fy_year')
    if not series_id:
        return JsonResponse({'success': False, 'error': 'Series ID is required'})
    try:
        from .year_filter_utils import get_current_financial_year
        from .utils import get_fy_date_range
        series = InvoiceSeries.objects.get(series_id=series_id, is_active=True)
        fy_year = int(fy_year) if fy_year else request.session.get('selected_year', get_current_financial_year())
        fy_start, fy_end = get_fy_date_range(fy_year)
        prefix = series.series_prefix or series.series_name

        # Gap-filling: find lowest available number
        fy_invoices = SalesInvoiceMaster.objects.filter(
            invoice_series=series,
            sales_invoice_date__gte=fy_start,
            sales_invoice_date__lte=fy_end,
        ).values_list('sales_invoice_no', flat=True)

        used_numbers = set()
        for inv_no in fy_invoices:
            try:
                used_numbers.add(int(inv_no.replace(prefix, '', 1)))
            except (ValueError, TypeError):
                continue

        next_num = 1
        while next_num in used_numbers:
            next_num += 1

        preview_number = f"{prefix}{next_num:06d}"
        fy_label = f"{fy_year}-{str(fy_year+1)[2:]}"
        return JsonResponse({'success': True, 'invoice_number': preview_number, 'series_name': series.series_name, 'fy_label': fy_label})
    except InvoiceSeries.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Series not found'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})

@login_required
def product_search_suggestions(request):
    """API endpoint for product search autocomplete suggestions"""
    query = request.GET.get('q', '').strip()
    
    if len(query) < 1:
        return JsonResponse({'success': False, 'error': 'Query too short'})
    
    try:
        products = ProductMaster.objects.filter(
            product_name__istartswith=query
        ).order_by('product_name')[:12]
        
        suggestions = []
        for product in products:
            try:
                # Get current stock for this product
                stock_info = get_stock_status(product.productid)
                current_stock = stock_info.get('current_stock', 0)
                
                suggestions.append({
                    'productid': product.productid,
                    'product_name': product.product_name,
                    'product_company': product.product_company,
                    'product_packing': product.product_packing,
                    'product_category': product.product_category,
                    'current_stock': current_stock,
                    'product_barcode': product.product_barcode or ''
                })
            except Exception as e:
                # If stock calculation fails, still include the product
                suggestions.append({
                    'productid': product.productid,
                    'product_name': product.product_name,
                    'product_company': product.product_company,
                    'product_packing': product.product_packing,
                    'product_category': product.product_category,
                    'current_stock': 0,
                    'product_barcode': product.product_barcode or ''
                })
        
        return JsonResponse({
            'success': True,
            'suggestions': suggestions,
            'count': len(suggestions)
        })
        
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e)
        })

@login_required
def add_sales_return_payment(request, return_id):
    return_invoice = get_object_or_404(ReturnSalesInvoiceMaster, return_sales_invoice_no=return_id)
    
    if request.method == 'POST':
        form = SalesReturnPaymentForm(request.POST)
        if form.is_valid():
            payment = form.save(commit=False)
            payment.return_sales_ip_invoice_no = return_invoice
            
            # Check if payment amount is valid
            if payment.return_sales_payment_amount > return_invoice.balance_due:
                messages.error(request, "Payment amount cannot exceed the remaining balance.")
                return redirect('add_sales_return_payment', return_id=return_id)
            
            payment.save()
            
            # Update return invoice paid amount
            return_invoice.return_sales_invoice_paid += payment.return_sales_payment_amount
            return_invoice.save()
            
            messages.success(request, f"Payment of {payment.return_sales_payment_amount} added successfully!")
            return redirect('sales_return_detail', pk=return_id)
    else:
        form = SalesReturnPaymentForm()
    
    context = {
        'form': form,
        'return_invoice': return_invoice,
        'balance': return_invoice.balance_due,
        'title': 'Add Sales Return Payment'
    }
    return render(request, 'returns/sales_return_payment_form.html', context)

@login_required
def edit_sales_return_payment(request, return_id, payment_id):
    return_invoice = get_object_or_404(ReturnSalesInvoiceMaster, return_sales_invoice_no=return_id)
    payment = get_object_or_404(ReturnSalesInvoicePaid, return_sales_payment_id=payment_id, return_sales_ip_invoice_no=return_id)
    
    original_amount = payment.return_sales_payment_amount
    
    if request.method == 'POST':
        form = SalesReturnPaymentForm(request.POST, instance=payment)
        if form.is_valid():
            new_payment = form.save(commit=False)
            difference = new_payment.return_sales_payment_amount - original_amount
            
            if new_payment.return_sales_payment_amount > return_invoice.balance_due + original_amount:
                messages.error(request, "Payment amount cannot exceed the return total.")
                return redirect('edit_sales_return_payment', return_id=return_id, payment_id=payment_id)
            
            new_payment.save()
            
            return_invoice.return_sales_invoice_paid += difference
            return_invoice.save()
            
            messages.success(request, f"Payment updated successfully!")
            return redirect('sales_return_detail', pk=return_id)
    else:
        form = SalesReturnPaymentForm(instance=payment)
    
    context = {
        'form': form,
        'return_invoice': return_invoice,
        'payment': payment,
        'balance': return_invoice.balance_due + payment.return_sales_payment_amount,
        'is_edit': True,
        'title': 'Edit Sales Return Payment'
    }
    return render(request, 'returns/sales_return_payment_form.html', context)

@login_required
def update_sales_return_api(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    
    try:
        data = json.loads(request.body)
        return_id = data.get('return_id')
        new_return_id = (data.get('new_return_id') or '').strip()
        customer_id = data.get('customer_id')
        return_date = data.get('return_date')
        return_charges = float(data.get('return_charges', 0))
        transport_charges = float(data.get('transport_charges', 0))
        whole_discount_input = float(data.get('whole_discount_amount', 0) or 0)
        whole_discount_type = data.get('whole_discount_type', 'percentage')
        total_tax = float(data.get('total_tax', 0) or 0)
        products = data.get('products', [])
        if whole_discount_type not in {'flat', 'percentage'}:
            return JsonResponse({'success': False, 'error': 'Invalid whole discount type'}, status=400)
        calculated_total, whole_discount_amount = _calculate_return_invoice_total(
            products, total_tax, return_charges + transport_charges,
            whole_discount_input, whole_discount_type
        )
        
        return_invoice = get_object_or_404(ReturnSalesInvoiceMaster, return_sales_invoice_no=return_id)
        if return_invoice.refund_received > 0.01 or return_invoice.credit_adjustments.exists():
            return JsonResponse({
                'success': False,
                'error': 'This sales return cannot be edited after a refund or return credit has been applied.',
            }, status=400)
        
        # Handle Return ID rename
        if new_return_id and new_return_id != return_id:
            if ReturnSalesInvoiceMaster.objects.filter(return_sales_invoice_no=new_return_id).exists():
                return JsonResponse({'success': False, 'error': f'Return ID "{new_return_id}" already exists'})
            
            from django.db import connection
            with connection.cursor() as cursor:
                cursor.execute('SET FOREIGN_KEY_CHECKS=0;')
            try:
                with transaction.atomic():
                    new_invoice = ReturnSalesInvoiceMaster.objects.create(
                        return_sales_invoice_no=new_return_id,
                        return_sales_invoice_date=datetime.strptime(return_date, '%Y-%m-%d').date() if return_date else return_invoice.return_sales_invoice_date,
                        return_sales_customerid_id=customer_id or return_invoice.return_sales_customerid_id,
                        return_sales_charges=return_charges,
                        transport_charges=transport_charges,
                        whole_discount_amount=whole_discount_amount,
                        whole_discount_type=whole_discount_type,
                        total_tax=total_tax,
                        sales_invoice_no_id=return_invoice.sales_invoice_no_id,
                        return_sales_invoice_total=calculated_total,
                        return_sales_invoice_paid=return_invoice.return_sales_invoice_paid,
                        credit_note_issued=return_invoice.credit_note_issued,
                    )
                    ReturnSalesMaster.objects.filter(return_sales_invoice_no=return_invoice).update(return_sales_invoice_no=new_invoice)
                    ReturnSalesInvoicePaid.objects.filter(return_sales_ip_invoice_no=return_invoice).update(return_sales_ip_invoice_no=new_invoice)
                    return_invoice.delete()
                    
                    if products:
                        ReturnSalesMaster.objects.filter(return_sales_invoice_no=new_invoice).delete()
                        _create_sales_return_items(new_invoice, customer_id, products)
                        new_invoice.save()
            finally:
                with connection.cursor() as cursor:
                    cursor.execute('SET FOREIGN_KEY_CHECKS=1;')
            
            return JsonResponse({'success': True, 'message': f'Sales Return updated to #{new_return_id}!', 'new_return_id': new_return_id})
        
        # No ID change — normal update
        with transaction.atomic():
            return_invoice.return_sales_customerid_id = customer_id or return_invoice.return_sales_customerid_id
            if return_date:
                return_invoice.return_sales_invoice_date = datetime.strptime(return_date, '%Y-%m-%d').date()
            return_invoice.return_sales_charges = return_charges
            return_invoice.transport_charges = transport_charges
            return_invoice.whole_discount_amount = whole_discount_amount
            return_invoice.whole_discount_type = whole_discount_type
            return_invoice.total_tax = total_tax

            ReturnSalesMaster.objects.filter(return_sales_invoice_no=return_invoice).delete()
            _create_sales_return_items(return_invoice, customer_id, products)
            return_invoice.return_sales_invoice_total = calculated_total
            return_invoice.save()
        
        return JsonResponse({'success': True, 'message': f'Sales Return #{return_invoice.return_sales_invoice_no} updated successfully!'})
        
    except ReturnSalesInvoiceMaster.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Sales return not found'}, status=404)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON data'}, status=400)
    except Exception as e:
        print(f"Error in update_sales_return_api: {e}")
        import traceback; traceback.print_exc()
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@login_required
def update_sales_return_settlement_api(request):
    if request.method != 'POST':
        return JsonResponse(
            {'success': False, 'error': 'Method not allowed'},
            status=405,
        )
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse(
            {'success': False, 'error': 'Invalid JSON data'},
            status=400,
        )
    return_id = data.get('return_id')
    if not return_id:
        return JsonResponse(
            {'success': False, 'error': 'Return ID is required.'},
            status=400,
        )

    try:
        with transaction.atomic():
            return_invoice = get_object_or_404(
                ReturnSalesInvoiceMaster.objects.select_for_update(),
                return_sales_invoice_no=return_id,
            )
            applied_credit = SalesReturnCreditAdjustment.objects.filter(
                return_invoice=return_invoice
            ).aggregate(total=Sum('amount'))['total'] or 0
            refund_amount, credit_note_selected = _parse_return_settlement_values(
                data,
                return_invoice.return_sales_invoice_total,
                applied_credit,
                'Refund paid to customer',
                'Customer credit note',
            )
            return_invoice.credit_note_issued = credit_note_selected
            _sync_sales_return_refund_payments(
                return_invoice,
                refund_amount,
            )
            return_invoice.save(
                update_fields=[
                    'return_sales_invoice_paid',
                    'credit_note_issued',
                ]
            )
    except ValueError as exc:
        return JsonResponse(
            {'success': False, 'error': str(exc)},
            status=400,
        )

    return JsonResponse({
        'success': True,
        'refund_paid': f'{float(refund_amount):.2f}',
        'credit_note_issued': credit_note_selected,
        'credit_available': f'{float(return_invoice.available_credit):.2f}',
    })


def _create_sales_return_items(return_invoice, customer_id, products):
    """Helper to create ReturnSalesMaster items and return total amount."""
    total_amount = 0
    new_items = []
    for product_data in products:
        try:
            product = ProductMaster.objects.get(productid=product_data['productid'])
            rate = float(product_data.get('return_rate', 0))
            qty = float(product_data.get('return_quantity', 0))
            discount = float(product_data.get('discount', 0))
            cgst = float(product_data.get('cgst', 2.5))
            sgst = float(product_data.get('sgst', 2.5))
            subtotal = rate * qty
            after_discount = subtotal * (1 - (discount / 100)) if discount else subtotal
            item_total = round(after_discount + (after_discount * cgst / 100) + (after_discount * sgst / 100), 2)
            new_items.append(ReturnSalesMaster(
                return_sales_invoice_no=return_invoice,
                return_customerid_id=customer_id,
                return_productid=product,
                return_product_name=product.product_name,
                return_product_company=product.product_company,
                return_product_packing=product.product_packing,
                return_product_batch_no=product_data.get('batch_no', ''),
                return_product_expiry=product_data.get('expiry', ''),
                return_product_MRP=float(product_data.get('mrp', 0)),
                return_sale_rate=rate,
                return_sale_quantity=qty,
                return_sale_free_qty=float(product_data.get('return_free_qty', 0)),
                return_sale_discount=discount,
                return_sale_calculation_mode='percentage',
                return_sale_cgst=cgst,
                return_sale_sgst=sgst,
                return_sale_total_amount=item_total,
                return_reason=product_data.get('reason', '')
            ))
            total_amount += item_total
        except ProductMaster.DoesNotExist:
            continue
    if new_items:
        ReturnSalesMaster.objects.bulk_create(new_items)
    return total_amount


@login_required
def delete_sales_return_item_api(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    
    if not request.user.user_type.lower() in ['admin']:
        return JsonResponse({'success': False, 'error': "You don't have permission to perform this action."}, status=403)
    
    try:
        data = json.loads(request.body)
        return_id = data.get('return_id')
        item_id = data.get('item_id')
        
        if not return_id or not item_id:
            return JsonResponse({'success': False, 'error': 'Return ID and Item ID are required'}, status=400)
        
        with transaction.atomic():
            return_invoice = get_object_or_404(ReturnSalesInvoiceMaster, return_sales_invoice_no=return_id)
            return_item = get_object_or_404(ReturnSalesMaster, return_sales_id=item_id)
            if return_invoice.refund_received > 0.01 or return_invoice.credit_adjustments.exists():
                return JsonResponse({
                    'success': False,
                    'error': 'Items cannot be deleted after a refund or return credit has been applied.',
                }, status=400)
            
            # Verify item belongs to the return
            if return_item.return_sales_invoice_no.return_sales_invoice_no != return_invoice.return_sales_invoice_no:
                return JsonResponse({'success': False, 'error': 'Item does not belong to this return'}, status=400)
            
            # Delete the item
            return_item.delete()
            
            # Recalculate return total
            total_items = ReturnSalesMaster.objects.filter(
                return_sales_invoice_no=return_invoice
            ).aggregate(Sum('return_sale_total_amount'))['return_sale_total_amount__sum'] or 0
            
            return_invoice.return_sales_invoice_total = round(
                total_items + return_invoice.return_sales_charges + (return_invoice.transport_charges or 0) - (return_invoice.whole_discount_amount or 0),
                2,
            )
            return_invoice.save()
            
            return JsonResponse({
                'success': True,
                'message': 'Item deleted successfully'
            })
            
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)

@login_required
def delete_sales_return_payment(request, return_id, payment_id):
    return_invoice = get_object_or_404(ReturnSalesInvoiceMaster, return_sales_invoice_no=return_id)
    payment = get_object_or_404(ReturnSalesInvoicePaid, return_sales_payment_id=payment_id, return_sales_ip_invoice_no=return_id)
    
    if request.method == 'POST':
        return_invoice.return_sales_invoice_paid -= payment.return_sales_payment_amount
        return_invoice.save()
        
        payment.delete()
        
        messages.success(request, "Payment deleted successfully!")
        return redirect('sales_return_detail', pk=return_id)
    
    context = {
        'payment': payment,
        'return_invoice': return_invoice,
        'title': 'Delete Sales Return Payment'
    }
    return render(request, 'returns/sales_return_payment_confirm_delete.html', context)

@login_required
def add_payment(request):
    if request.method == 'POST':
        # Handle AJAX request
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            try:
                # Validate required fields first
                payment_date = request.POST.get('payment_date')
                payment_amount = request.POST.get('payment_amount')
                payment_mode = request.POST.get('payment_mode')
                invoice_id = request.POST.get('ip_invoiceid')
                payment_ref_no = request.POST.get('payment_ref_no', '')
                bank_name = request.POST.get('bank_name', '')
                
                if not all([payment_date, payment_amount, payment_mode, invoice_id]):
                    return JsonResponse({
                        'success': False,
                        'error': 'Missing required fields'
                    })
                
                # Get the invoice
                try:
                    invoice = InvoiceMaster.objects.get(invoiceid=invoice_id)
                except InvoiceMaster.DoesNotExist:
                    return JsonResponse({
                        'success': False,
                        'error': 'Invoice not found'
                    })
                
                # Validate payment amount
                try:
                    payment_amount = float(payment_amount)
                    if payment_amount <= 0:
                        return JsonResponse({
                            'success': False,
                            'error': 'Payment amount must be greater than 0'
                        })
                except (ValueError, TypeError):
                    return JsonResponse({
                        'success': False,
                        'error': 'Invalid payment amount'
                    })
                
                # Check if payment exceeds balance
                balance = invoice.balance_due
                if payment_amount > balance:
                    return JsonResponse({
                        'success': False,
                        'error': f'Payment amount cannot exceed balance of ₹{balance:.2f}'
                    })
                
                # Parse date
                try:
                    from datetime import datetime
                    payment_date = datetime.strptime(payment_date, '%Y-%m-%d').date()
                except ValueError:
                    return JsonResponse({
                        'success': False,
                        'error': 'Invalid date format'
                    })
                
                # Handle bank name for bank transfer
                if payment_mode == 'bank_transfer' and bank_name:
                    payment_mode = f'bank_transfer - {bank_name}'
                
                # Use database transaction to ensure data consistency
                with transaction.atomic():
                    # Create payment record
                    payment = InvoicePaid.objects.create(
                        ip_invoiceid=invoice,
                        payment_date=payment_date,
                        payment_amount=payment_amount,
                        payment_mode=payment_mode,
                        payment_ref_no=payment_ref_no
                    )
                    
                    # Payment signals recalculate the invoice's paid amount.
                    invoice.refresh_from_db()
                    balance = invoice.balance_due
                    
                    # Calculate new balance for response
                    new_balance = invoice.balance_due
                    
                    # Update all related purchase invoice lists and details
                    # This ensures that wherever this invoice appears, the payment status is updated
                    
                    # Log the payment for audit trail
                    print(f"Payment added: Invoice #{invoice.invoice_no}, Amount: ₹{payment_amount}, New Balance: ₹{new_balance}")
                
                return JsonResponse({
                    'success': True,
                    'message': f'Payment of ₹{payment_amount:.2f} added successfully! Invoice balance updated.',
                    'payment_id': payment.payment_id,
                    'invoice_no': invoice.invoice_no,
                    'supplier_name': invoice.supplierid.supplier_name,
                    'new_balance': float(new_balance),
                    'payment_status': 'Paid' if new_balance <= 0.01 else 'Partial' if invoice.invoice_paid > 0 else 'Unpaid'
                })
                    
            except Exception as e:
                import traceback
                print(f"Payment error: {str(e)}")
                print(traceback.format_exc())
                return JsonResponse({
                    'success': False,
                    'error': f'Server error: {str(e)}'
                })
        
        # Handle regular form submission (fallback)
        form = PaymentForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                payment = form.save()
                invoice = payment.ip_invoiceid
                invoice.refresh_from_db()
                
            messages.success(request, f"Payment of ₹{payment.payment_amount} added successfully! Invoice updated.")
            return redirect('add_payment')  # Redirect back to payment form for next payment
    else:
        form = PaymentForm()
    
    context = {
        'form': form,
        'title': 'Add Payment'
    }
    return render(request, 'finance/payment_form.html', context)

@login_required
def search_supplier_invoices(request):
    query = request.GET.get('q', '').strip()
    results = []
    
    if len(query) >= 2:
        # Search suppliers and their invoices
        suppliers = SupplierMaster.objects.filter(
            supplier_name__icontains=query
        )[:10]
        
        for supplier in suppliers:
            invoices = InvoiceMaster.objects.filter(
                supplierid=supplier
            ).prefetch_related('applied_return_credits').order_by('-invoice_date')
            
            supplier_results = []
            for invoice in invoices:
                balance = invoice.balance_due
                if balance > 0:  # Only show invoices with outstanding balance
                    supplier_results.append({
                        'id': invoice.invoiceid,
                        'text': f"{supplier.supplier_name} - Invoice #{invoice.invoice_no} (₹{balance:.2f} due)",
                        'supplier_name': supplier.supplier_name,
                        'invoice_no': invoice.invoice_no,
                        'invoice_date': invoice.invoice_date.strftime('%d-%m-%Y'),
                        'total_amount': float(invoice.invoice_total),
                        'paid_amount': float(invoice.invoice_paid),
                        'balance_amount': float(balance)
                    })
            results.extend(supplier_results[:5])
    
    return JsonResponse(results, safe=False)

@login_required
def search_customer_invoices(request):
    query = request.GET.get('q', '').strip()
    results = []
    
    if len(query) >= 2:
        # Search customers and their invoices
        customers = CustomerMaster.objects.filter(
            customer_name__icontains=query
        )[:10]
        
        for customer in customers:
            # Get unpaid or partially paid invoices for this customer
            invoices = SalesInvoiceMaster.objects.filter(
                customerid=customer,

            ).order_by('-sales_invoice_date')[:5]
            
            for invoice in invoices:
                balance = invoice.balance_due
                if balance > 0:  # Only show invoices with outstanding balance
                    results.append({
                        'invoice_no': invoice.sales_invoice_no,
                        'customer_id': customer.customerid,
                        'customer_name': customer.customer_name,
                        'invoice_date': invoice.sales_invoice_date.strftime('%d-%m-%Y'),
                        'total_amount': float(invoice.sales_invoice_total),
                        'paid_amount': float(invoice.sales_invoice_paid),
                        'balance_amount': float(balance)
                    })
    
    return JsonResponse(results, safe=False)

@login_required
def add_receipt(request):
    if request.method == 'POST':
        try:
            # Get form data
            sales_invoice_no = request.POST.get('sales_invoice')
            receipt_date = request.POST.get('receipt_date')
            receipt_amount = float(request.POST.get('receipt_amount', 0))
            receipt_method = request.POST.get('receipt_method')
            receipt_reference = request.POST.get('receipt_reference', '')
            bank_name = request.POST.get('bank_name', '')
            
            # Validate required fields
            if not sales_invoice_no:
                raise ValueError('Please select an invoice')
            if not receipt_date:
                raise ValueError('Receipt date is required')
            if receipt_amount <= 0:
                raise ValueError('Receipt amount must be greater than 0')
            if not receipt_method:
                raise ValueError('Receipt method is required')
            
            # Get the sales invoice
            invoice = get_object_or_404(SalesInvoiceMaster, sales_invoice_no=sales_invoice_no)
            
            # Validate amount doesn't exceed balance
            balance = invoice.balance_due
            if receipt_amount > balance:
                raise ValueError(f'Receipt amount cannot exceed balance of ₹{balance:.2f}')
            
            # Handle bank transfer method with bank name
            if receipt_method == 'bank_transfer' and bank_name:
                receipt_method = f'bank-{bank_name}'
            
            # Parse date - SalesInvoicePaid uses DateTimeField
            from datetime import datetime
            try:
                parsed_date = datetime.strptime(receipt_date, '%Y-%m-%d')
            except ValueError:
                raise ValueError('Invalid date format')
            
            # Create receipt record in SalesInvoicePaid
            receipt = SalesInvoicePaid.objects.create(
                sales_ip_invoice_no=invoice,
                sales_payment_date=parsed_date,
                sales_payment_amount=receipt_amount,
                sales_payment_mode=receipt_method,
                sales_payment_ref_no=receipt_reference
            )
            
            # Update invoice paid amount
            invoice.sales_invoice_paid += receipt_amount
            invoice.save()
            
            success_msg = f'Receipt of ₹{receipt_amount:.2f} added successfully!'
            
            # Handle AJAX request
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': True,
                    'message': success_msg
                })
            
            messages.success(request, success_msg)
            return redirect('add_receipt')
            
        except ValueError as e:
            error_msg = str(e)
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': False,
                    'error': error_msg
                })
            messages.error(request, error_msg)
        except Exception as e:
            error_msg = f'Error adding receipt: {str(e)}'
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': False,
                    'error': error_msg
                })
            messages.error(request, error_msg)
    
    context = {
        'title': 'Add Receipt'
    }
    return render(request, 'finance/receipt_form.html', context)

@login_required
def payment_list(request):
    payments = InvoicePaid.objects.select_related('ip_invoiceid__supplierid').order_by('-payment_date')
    
    # Search functionality
    search_query = request.GET.get('search', '')
    if search_query:
        payments = payments.filter(
            Q(ip_invoiceid__invoice_no__icontains=search_query) |
            Q(ip_invoiceid__supplierid__supplier_name__icontains=search_query) |
            Q(payment_ref_no__icontains=search_query)
        )
    
    # Filter by date range
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    if start_date and end_date:
        try:
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date, '%Y-%m-%d').date()
            payments = payments.filter(payment_date__range=[start_date, end_date])
        except ValueError:
            messages.error(request, "Invalid date format. Please use YYYY-MM-DD.")
    
    # Calculate total amount
    total_amount = payments.aggregate(Sum('payment_amount'))['payment_amount__sum'] or 0
    
    # Pagination
    paginator = Paginator(payments, 15)
    page_number = request.GET.get('page')
    payments = paginator.get_page(page_number)
    
    context = {
        'payments': payments,
        'search_query': search_query,
        'start_date': start_date if 'start_date' in locals() else '',
        'end_date': end_date if 'end_date' in locals() else '',
        'total_amount': total_amount,
        'title': 'Payment List'
    }
    return render(request, 'finance/payment_list.html', context)

@login_required
def edit_payment(request, pk):
    payment = get_object_or_404(InvoicePaid, pk=pk)
    original_amount = payment.payment_amount
    
    if request.method == 'POST':
        form = PaymentForm(request.POST, instance=payment)
        if form.is_valid():
            new_payment = form.save(commit=False)
            difference = new_payment.payment_amount - original_amount
            
            # Update invoice paid amount
            invoice = new_payment.ip_invoiceid
            if new_payment.payment_amount > invoice.balance_due + original_amount:
                messages.error(request, "Payment amount cannot exceed the invoice balance after return-credit adjustments.")
                return redirect('edit_payment', pk=pk)
            
            new_payment.save()
            invoice.refresh_from_db()
            
            messages.success(request, "Payment updated successfully!")
            return redirect('payment_list')
    else:
        form = PaymentForm(instance=payment)
    
    context = {
        'form': form,
        'payment': payment,
        'title': 'Edit Payment'
    }
    return render(request, 'finance/payment_form.html', context)

@login_required
def delete_payment(request, pk):
    if not request.user.user_type.lower() in ['admin']:
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('payment_list')
    
    payment = get_object_or_404(InvoicePaid, pk=pk)
    
    if request.method == 'POST':
        # Update invoice paid amount
        invoice = payment.ip_invoiceid
        invoice.invoice_paid -= payment.payment_amount
        invoice.save()
        
        # Delete payment
        payment.delete()
        
        messages.success(request, "Payment deleted successfully!")
        return redirect('payment_list')
    
    context = {
        'payment': payment,
        'title': 'Delete Payment'
    }
    return render(request, 'finance/payment_confirm_delete.html', context)

@login_required
def export_payments_pdf(request):
    from django.http import HttpResponse
    from reportlab.pdfgen import canvas
    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph
    from reportlab.lib.styles import getSampleStyleSheet
    import io
    
    # Get filtered payments
    payments = InvoicePaid.objects.select_related('ip_invoiceid__supplierid').order_by('-payment_date')
    
    search_query = request.GET.get('search', '')
    if search_query:
        payments = payments.filter(
            Q(ip_invoiceid__invoice_no__icontains=search_query) |
            Q(ip_invoiceid__supplierid__supplier_name__icontains=search_query)
        )
    
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    if start_date and end_date:
        try:
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date, '%Y-%m-%d').date()
            payments = payments.filter(payment_date__range=[start_date, end_date])
        except ValueError:
            pass
    
    # Create PDF
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=letter)
    elements = []
    
    # Title
    styles = getSampleStyleSheet()
    title = Paragraph("Payments Report", styles['Title'])
    elements.append(title)
    
    # Table data
    data = [['Date', 'Supplier', 'Invoice No', 'Amount', 'Method', 'Reference']]
    total_amount = 0
    
    for payment in payments:
        data.append([
            payment.payment_date.strftime('%d-%m-%Y'),
            payment.ip_invoiceid.supplierid.supplier_name,
            payment.ip_invoiceid.invoice_no,
            f'₹{payment.payment_amount:.2f}',
            payment.payment_mode or '-',
            payment.payment_ref_no or '-'
        ])
        total_amount += payment.payment_amount
    
    # Add total row
    data.append(['', '', '', f'₹{total_amount:.2f}', '', ''])
    
    # Create table
    table = Table(data)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 14),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
        ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
        ('GRID', (0, 0), (-1, -1), 1, colors.black)
    ]))
    
    elements.append(table)
    doc.build(elements)
    
    buffer.seek(0)
    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="payments_report.pdf"'
    return response

@login_required
def export_payments_excel(request):
    import openpyxl
    from django.http import HttpResponse
    from openpyxl.styles import Font, Alignment
    
    # Get filtered payments
    payments = InvoicePaid.objects.select_related('ip_invoiceid__supplierid').order_by('-payment_date')
    
    search_query = request.GET.get('search', '')
    if search_query:
        payments = payments.filter(
            Q(ip_invoiceid__invoice_no__icontains=search_query) |
            Q(ip_invoiceid__supplierid__supplier_name__icontains=search_query)
        )
    
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    if start_date and end_date:
        try:
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date, '%Y-%m-%d').date()
            payments = payments.filter(payment_date__range=[start_date, end_date])
        except ValueError:
            pass
    
    # Create workbook
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Payments Report"
    
    # Headers
    headers = ['Date', 'Supplier', 'Invoice No', 'Amount', 'Method', 'Reference']
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal='center')
    
    # Data
    total_amount = 0
    for row, payment in enumerate(payments, 2):
        ws.cell(row=row, column=1, value=payment.payment_date.strftime('%d-%m-%Y'))
        ws.cell(row=row, column=2, value=payment.ip_invoiceid.supplierid.supplier_name)
        ws.cell(row=row, column=3, value=payment.ip_invoiceid.invoice_no)
        ws.cell(row=row, column=4, value=payment.payment_amount)
        ws.cell(row=row, column=5, value=payment.payment_mode or '-')
        ws.cell(row=row, column=6, value=payment.payment_ref_no or '-')
        total_amount += payment.payment_amount
    
    # Total row
    total_row = len(list(payments)) + 2
    ws.cell(row=total_row, column=3, value='Total:')
    ws.cell(row=total_row, column=4, value=total_amount)
    
    # Auto-adjust column widths
    for column in ws.columns:
        max_length = 0
        column_letter = column[0].column_letter
        for cell in column:
            try:
                if len(str(cell.value)) > max_length:
                    max_length = len(str(cell.value))
            except:
                pass
        adjusted_width = (max_length + 2)
        ws.column_dimensions[column_letter].width = adjusted_width
    
    # Create response
    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename="payments_report.xlsx"'
    wb.save(response)
    return response

@login_required
def receipt_list(request):
    receipts = SalesInvoicePaid.objects.all().order_by('-receipt_date')
    
    # Search functionality
    search_query = request.GET.get('search', '')
    if search_query:
        receipts = receipts.filter(
            Q(customer__customer_name__icontains=search_query) |
            Q(sales_invoice__sales_invoice_no__icontains=search_query) |
            Q(receipt_reference__icontains=search_query)
        )
    
    # Filter by date range
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    if start_date and end_date:
        try:
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date, '%Y-%m-%d').date()
            receipts = receipts.filter(receipt_date__range=[start_date, end_date])
        except ValueError:
            messages.error(request, "Invalid date format. Please use YYYY-MM-DD.")
    
    # Calculate total amount
    total_amount = receipts.aggregate(Sum('receipt_amount'))['receipt_amount__sum'] or 0
    
    # Pagination
    paginator = Paginator(receipts, 15)
    page_number = request.GET.get('page')
    receipts = paginator.get_page(page_number)
    
    context = {
        'receipts': receipts,
        'search_query': search_query,
        'start_date': start_date if 'start_date' in locals() else '',
        'end_date': end_date if 'end_date' in locals() else '',
        'total_amount': total_amount,
        'title': 'Receipt List'
    }
    return render(request, 'finance/receipt_list.html', context)

@login_required
@login_required
def edit_receipt(request, pk):
    receipt = get_object_or_404(receipt_id=pk)
    
    if request.method == 'POST':
        form = ReceiptForm(request.POST, instance=receipt)
        if form.is_valid():
            form.save()
            messages.success(request, "Receipt updated successfully!")
            return redirect('receipt_list')
    else:
        form = ReceiptForm(instance=receipt)
    
    context = {
        'form': form,
        'receipt': receipt,
        'title': 'Edit Receipt'
    }
    return render(request, 'finance/receipt_form.html', context)

@login_required
def delete_receipt(request, pk):
    if not request.user.user_type.lower() in ['admin']:
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('receipt_list')
    
    receipt = get_object_or_404(receipt_id=pk)
    
    if request.method == 'POST':
        receipt.delete()
        messages.success(request, "Receipt deleted successfully!")
        return redirect('receipt_list')
    
    context = {
        'receipt': receipt,
        'title': 'Delete Receipt'
    }
    return render(request, 'finance/receipt_confirm_delete.html', context)

@login_required
def export_receipts_pdf(request):
    from django.http import HttpResponse
    from reportlab.pdfgen import canvas
    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph
    from reportlab.lib.styles import getSampleStyleSheet
    import io
    
    # Get filtered receipts
    receipts = SalesInvoicePaid.objects.all().order_by('-receipt_date')
    
    search_query = request.GET.get('search', '')
    if search_query:
        receipts = receipts.filter(
            Q(customer__customer_name__icontains=search_query) |
            Q(sales_invoice__sales_invoice_no__icontains=search_query)
        )
    
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    if start_date and end_date:
        try:
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date, '%Y-%m-%d').date()
            receipts = receipts.filter(receipt_date__range=[start_date, end_date])
        except ValueError:
            pass
    
    # Create PDF
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=letter)
    elements = []
    
    # Title
    styles = getSampleStyleSheet()
    title = Paragraph("Receipts Report", styles['Title'])
    elements.append(title)
    
    # Table data
    data = [['Date', 'Customer', 'Amount', 'Method', 'Reference']]
    total_amount = 0
    
    for receipt in receipts:
        data.append([
            receipt.receipt_date.strftime('%d-%m-%Y'),
            receipt.customer.customer_name if receipt.customer else '-',
            f'₹{receipt.receipt_amount:.2f}',
            receipt.receipt_method or '-',
            receipt.receipt_reference or '-'
        ])
        total_amount += receipt.receipt_amount
    
    # Add total row
    data.append(['', '', f'₹{total_amount:.2f}', '', ''])
    
    # Create table
    table = Table(data)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 14),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
        ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
        ('GRID', (0, 0), (-1, -1), 1, colors.black)
    ]))
    
    elements.append(table)
    doc.build(elements)
    
    buffer.seek(0)
    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="receipts_report.pdf"'
    return response

@login_required
def export_receipts_excel(request):
    import openpyxl
    from django.http import HttpResponse
    from openpyxl.styles import Font, Alignment
    
    # Get filtered receipts
    receipts = SalesInvoicePaid.objects.all().order_by('-receipt_date')
    
    search_query = request.GET.get('search', '')
    if search_query:
        receipts = receipts.filter(
            Q(customer__customer_name__icontains=search_query) |
            Q(sales_invoice__sales_invoice_no__icontains=search_query)
        )
    
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    if start_date and end_date:
        try:
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date, '%Y-%m-%d').date()
            receipts = receipts.filter(receipt_date__range=[start_date, end_date])
        except ValueError:
            pass
    
    # Create workbook
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Receipts Report"
    
    # Headers
    headers = ['Date', 'Customer', 'Amount', 'Method', 'Reference']
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal='center')
    
    # Data
    total_amount = 0
    for row, receipt in enumerate(receipts, 2):
        ws.cell(row=row, column=1, value=receipt.receipt_date.strftime('%d-%m-%Y'))
        ws.cell(row=row, column=2, value=receipt.customer.customer_name if receipt.customer else '-')
        ws.cell(row=row, column=3, value=receipt.receipt_amount)
        ws.cell(row=row, column=4, value=receipt.receipt_method or '-')
        ws.cell(row=row, column=5, value=receipt.receipt_reference or '-')
        total_amount += receipt.receipt_amount
    
    # Total row
    total_row = len(list(receipts)) + 2
    ws.cell(row=total_row, column=2, value='Total:')
    ws.cell(row=total_row, column=3, value=total_amount)
    
    # Auto-adjust column widths
    for column in ws.columns:
        max_length = 0
        column_letter = column[0].column_letter
        for cell in column:
            try:
                if len(str(cell.value)) > max_length:
                    max_length = len(str(cell.value))
            except:
                pass
        adjusted_width = (max_length + 2)
        ws.column_dimensions[column_letter].width = adjusted_width
    
    # Create response
    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename="receipts_report.xlsx"'
    wb.save(response)
    return response

@login_required
def inventory_list(request):
    from django.db.models import Avg, Case, When, FloatField, Sum
    from django.http import JsonResponse

    # Get search query and offset
    search_query = request.GET.get('search', '').strip()
    offset = int(request.GET.get('offset', 0))
    limit = 50  # Reduced for better performance

    # Base query for products
    products_query = ProductMaster.objects.all().order_by('product_name')
    
    # Enhanced search filter - startswith only
    if search_query:
        products_query = products_query.filter(
            Q(product_name__istartswith=search_query) |
            Q(product_company__istartswith=search_query) |
            Q(product_salt__istartswith=search_query)
        )
    
    # Get total count for "More" button logic
    total_products = products_query.count()
    
    # Get products with offset and limit
    products = products_query[offset:offset + limit]
    
    # ========== OPTIMIZED: Batch Query Approach (90% Faster) ==========
    # OLD SLOW METHOD (Commented): Loop through each product, query batches individually (N+1 problem)
    # NEW FAST METHOD: Single batch query for all products at once
    
    product_ids = [p.productid for p in products]
    
    # Batch fetch all purchases with stock calculation
    purchases = PurchaseMaster.objects.filter(
        productid__in=product_ids
    ).values(
        'productid', 'product_batch_no', 'product_expiry', 'product_MRP'
    ).annotate(
        purchased=Sum('product_quantity', output_field=FloatField()),
        sold=Coalesce(
            Sum('productid__salesmaster__sale_quantity',
                filter=Q(productid__salesmaster__product_batch_no=F('product_batch_no')),
                output_field=FloatField()),
            Value(0.0),
            output_field=FloatField()
        )
    ).annotate(stock=F('purchased') - F('sold')).filter(stock__gt=0)
    
    # Batch fetch all challans with stock calculation
    challans = SupplierChallanMaster.objects.filter(
        product_id__in=product_ids
    ).values(
        'product_id', 'product_batch_no', 'product_expiry', 'product_mrp'
    ).annotate(
        purchased=Sum('product_quantity', output_field=FloatField()),
        sold=Coalesce(
            Sum('product_id__salesmaster__sale_quantity',
                filter=Q(product_id__salesmaster__product_batch_no=F('product_batch_no')),
                output_field=FloatField()),
            Value(0.0),
            output_field=FloatField()
        )
    ).annotate(stock=F('purchased') - F('sold')).filter(stock__gt=0)
    
    # Batch fetch all rates in one query
    all_rates = {}
    for rate in SaleRateMaster.objects.filter(productid__in=product_ids).values(
        'productid', 'product_batch_no', 'rate_A', 'rate_B', 'rate_C'
    ):
        key = (rate['productid'], rate['product_batch_no'])
        all_rates[key] = {
            'rate_A': float(rate['rate_A'] or 0),
            'rate_B': float(rate['rate_B'] or 0),
            'rate_C': float(rate['rate_C'] or 0)
        }
    
    # Build product inventory map
    product_inventory = {}
    
    # Process purchases
    for p in purchases:
        pid = p['productid']
        if pid not in product_inventory:
            product_inventory[pid] = {'batches': [], 'total_stock': 0}
        
        batch_key = (pid, p['product_batch_no'])
        rates = all_rates.get(batch_key, {'rate_A': 0, 'rate_B': 0, 'rate_C': 0})
        
        product_inventory[pid]['batches'].append({
            'batch_no': p['product_batch_no'],
            'expiry': p['product_expiry'] or '',
            'mrp': float(p['product_MRP'] or 0),
            'stock': float(p['stock']),
            'rates': rates
        })
        product_inventory[pid]['total_stock'] += float(p['stock'])
    
    # Process challans
    for c in challans:
        pid = c['product_id']
        if pid not in product_inventory:
            product_inventory[pid] = {'batches': [], 'total_stock': 0}
        
        batch_key = (pid, c['product_batch_no'])
        rates = all_rates.get(batch_key, {'rate_A': 0, 'rate_B': 0, 'rate_C': 0})
        
        # Check if batch exists
        existing = next((b for b in product_inventory[pid]['batches'] 
                        if b['batch_no'] == c['product_batch_no']), None)
        
        if existing:
            existing['stock'] += float(c['stock'])
            product_inventory[pid]['total_stock'] += float(c['stock'])
        else:
            product_inventory[pid]['batches'].append({
                'batch_no': c['product_batch_no'],
                'expiry': c['product_expiry'] or '',
                'mrp': float(c['product_mrp'] or 0),
                'stock': float(c['stock']),
                'rates': rates
            })
            product_inventory[pid]['total_stock'] += float(c['stock'])
    
    # Build final inventory data
    inventory_data = []
    for product in products:
        pid = product.productid
        inv = product_inventory.get(pid, {'batches': [], 'total_stock': 0})
        
        batches_info = inv['batches']
        current_stock = inv['total_stock']
        
        # Calculate stock value using first batch MRP
        if batches_info:
            first_batch = batches_info[0]
            stock_value = current_stock * first_batch['mrp']
            batch_no = first_batch['batch_no']
            expiry_date = first_batch['expiry']
            batch_rates = first_batch['rates']
        else:
            stock_value = 0
            batch_no = None
            expiry_date = None
            batch_rates = {'rate_A': 0, 'rate_B': 0, 'rate_C': 0}
        
        inventory_data.append({
            'product': product,
            'current_stock': current_stock,
            'stock_value': stock_value,
            'batch_no': batch_no,
            'expiry_date': expiry_date,
            'batch_rates': batch_rates,
            'batches_info': batches_info,
            'status': 'Out of Stock' if current_stock <= 0 else 'Low Stock' if current_stock < 10 else 'In Stock'
        })
    # ========== END OPTIMIZATION ==========
    
    # Check if AJAX request for loading more products
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        # Return JSON response for AJAX requests
        from django.template.loader import render_to_string
        html_content = render_to_string('inventory/inventory_list_partial.html', {
            'inventory_data': inventory_data
        }, request=request)
        
        # Calculate stats for the new batch
        batch_total_value = sum(item['stock_value'] for item in inventory_data)
        batch_out_of_stock = sum(1 for item in inventory_data if item['current_stock'] <= 0)
        batch_low_stock = sum(1 for item in inventory_data if 0 < item['current_stock'] < 10)
        
        return JsonResponse({
            'success': True,
            'html': html_content,
            'has_more': (offset + limit) < total_products,
            'next_offset': offset + limit,
            'loaded_count': len(inventory_data),
            'total_count': total_products,
            'batch_stats': {
                'total_value': batch_total_value,
                'out_of_stock': batch_out_of_stock,
                'low_stock': batch_low_stock
            }
        })
    
    # Quick summary stats from current batch only (for performance)
    page_total_value = sum(item['stock_value'] for item in inventory_data)
    page_out_of_stock = sum(1 for item in inventory_data if item['current_stock'] <= 0)
    page_low_stock = sum(1 for item in inventory_data if 0 < item['current_stock'] < 10)
    
    # Get pharmacy details
    try:
        pharmacy = Pharmacy_Details.objects.first()
    except:
        pharmacy = None
    
    context = {
        'inventory_data': inventory_data,
        'total_products': total_products,
        'page_total_value': page_total_value,
        'page_out_of_stock': page_out_of_stock,
        'page_low_stock': page_low_stock,
        'search_query': search_query,
        'has_more': (offset + limit) < total_products,
        'next_offset': offset + limit,
        'title': 'Inventory - All Products',
        'pharmacy': pharmacy
    }
    return render(request, 'inventory/inventory_list.html', context)

@login_required
def batch_inventory_report(request):
    from django.core.paginator import Paginator
    from .fast_inventory import FastInventory
    from .inventory_date_filters import get_inventory_date_range
    
    search_query = request.GET.get('search', '').strip()
    start_date, end_date, valid_range = get_inventory_date_range(request)

    all_grouped = []
    if valid_range:
        all_grouped = FastInventory.get_batch_inventory_grouped(
            search_query,
            start_date=start_date,
            end_date=end_date,
        )

    # Pagination on products (not batches)
    paginator = Paginator(all_grouped, 50)
    page_number = request.GET.get('page')
    products_page = paginator.get_page(page_number)
    grouped_page = list(products_page)
    query_params = request.GET.copy()
    query_params.pop('page', None)

    page_total_value = sum(p['total_value'] for p in grouped_page)

    context = {
        'grouped_data': grouped_page,
        'products_page': products_page,
        'page_total_value': page_total_value,
        'search_query': search_query,
        'date_from': start_date,
        'date_to': end_date,
        'query_without_page': query_params.urlencode(),
        'title': 'Batch-wise Inventory Report'
    }
    return render(request, 'reports/batch_inventory_report.html', context)

@login_required
@login_required
@login_required
def dateexpiry_inventory_report(request):
    from .fast_inventory import FastInventory
    from .inventory_date_filters import get_inventory_date_range
    
    search_query = request.GET.get('search', '')
    start_date, end_date, valid_range = get_inventory_date_range(
        request,
        legacy_start=('expiry_from',),
        legacy_end=('expiry_to',),
    )

    if valid_range:
        expiry_data, total_value = FastInventory.get_dateexpiry_inventory_data(
            search_query, start_date=start_date, end_date=end_date
        )
    else:
        expiry_data, total_value = [], 0
    
    # Pagination - 50 entries per page
    paginator = Paginator(expiry_data, 50)
    page_number = request.GET.get('page')
    expiry_data_page = paginator.get_page(page_number)
    query_params = request.GET.copy()
    query_params.pop('page', None)
    
    # Get pharmacy details
    try:
        pharmacy = Pharmacy_Details.objects.first()
    except:
        pharmacy = None
    
    context = {
        'expiry_data': expiry_data_page,
        'total_value': total_value,
        'search_query': search_query,
        'date_from': start_date,
        'date_to': end_date,
        'query_without_page': query_params.urlencode(),
        'pharmacy': pharmacy,
        'title': 'Date-wise Inventory Report'
    }
    return render(request, 'reports/dateexpiry_inventory_report.html', context)

def sales_report(request):
    from .sales2_views import sales2_report
    return sales2_report(request)

@login_required
def purchase_report(request):
    from .purchase2_views import purchase2_report
    return purchase2_report(request)

@login_required
def financial_report(request):
    from datetime import datetime, timedelta
    from django.db.models import Sum, F
    from django.core.paginator import Paginator

    start_date_str = request.GET.get('start_date', '')
    end_date_str   = request.GET.get('end_date', '')
    product_id_str = request.GET.get('product_id', '')
    product_search = request.GET.get('product_search', '')
    page_number    = request.GET.get('page', 1)

    start_date = None
    end_date   = None
    financial_rows = []

    if start_date_str and end_date_str:
        try:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
            end_date   = datetime.strptime(end_date_str,   '%Y-%m-%d').date()
        except (ValueError, TypeError):
            start_date = end_date = None

    if start_date and end_date:
        # ── Sales transactions ──────────────────────────────────────────
        sales_qs = SalesMaster.objects.filter(
            sales_invoice_no__sales_invoice_date__range=[start_date, end_date]
        ).select_related('sales_invoice_no__customerid', 'productid')

        if product_id_str:
            sales_qs = sales_qs.filter(productid=product_id_str)
        elif product_search:
            sales_qs = sales_qs.filter(product_name__icontains=product_search)

        for s in sales_qs:
            # purchase rate for this batch
            from .models import PurchaseMaster as PM
            pur = PM.objects.filter(
                productid=s.productid,
                product_batch_no=s.product_batch_no
            ).first()
            purchase_rate = float(pur.product_purchase_rate) if pur else 0.0

            qty          = float(s.sale_quantity or 0)
            sale_rate    = float(s.sale_rate or 0)
            mrp          = float(s.product_MRP or 0)
            cgst         = float(s.sale_cgst or 0)
            sgst         = float(s.sale_sgst or 0)
            gst_rate     = cgst + sgst

            sales_value  = float(s.sale_total_amount or 0)
            # taxable = sales_value / (1 + gst_rate/100)
            taxable      = sales_value / (1 + gst_rate / 100) if gst_rate else sales_value
            gst_amount   = sales_value - taxable
            purchase_cost = purchase_rate * qty
            profit       = taxable - purchase_cost
            profit_pct   = (profit / purchase_cost * 100) if purchase_cost else 0

            customer_name = ''
            try:
                customer_name = s.sales_invoice_no.customerid.customer_name
            except Exception:
                pass

            financial_rows.append({
                'date':             s.sales_invoice_no.sales_invoice_date,
                'type':             'Sale',
                'invoice_no':       s.sales_invoice_no.sales_invoice_no,
                'customer':         customer_name,
                'product_name':     s.product_name,
                'company':          s.product_company,
                'batch_no':         s.product_batch_no,
                'quantity':         qty,
                'mrp':              mrp,
                'purchase_rate':    purchase_rate,
                'sale_rate':        sale_rate,
                'gst_amount':       gst_amount,
                'purchase_cost':    purchase_cost,
                'sales_value':      sales_value,
                'profit':           profit,
                'profit_percentage': profit_pct,
            })

        # ── Purchase transactions ────────────────────────────────────────
        from .models import PurchaseMaster as PM2
        purchase_qs = PM2.objects.filter(
            product_invoiceid__invoice_date__range=[start_date, end_date]
        ).select_related('product_invoiceid__supplierid', 'productid')

        if product_id_str:
            purchase_qs = purchase_qs.filter(productid=product_id_str)
        elif product_search:
            purchase_qs = purchase_qs.filter(product_name__icontains=product_search)

        for p in purchase_qs:
            qty           = float(p.product_quantity or 0)
            purchase_rate = float(p.product_purchase_rate or 0)
            mrp           = float(p.product_MRP or 0)
            cgst          = float(p.CGST or 0)
            sgst          = float(p.SGST or 0)
            gst_rate      = cgst + sgst
            purchase_cost = float(p.total_amount or purchase_rate * qty)
            gst_amount    = purchase_cost * gst_rate / (100 + gst_rate) if gst_rate else 0

            supplier_name = ''
            try:
                supplier_name = p.product_invoiceid.supplierid.supplier_name
            except Exception:
                pass

            financial_rows.append({
                'date':             p.product_invoiceid.invoice_date,
                'type':             'Purchase',
                'invoice_no':       p.product_invoice_no,
                'customer':         supplier_name,
                'product_name':     p.product_name,
                'company':          p.product_company,
                'batch_no':         p.product_batch_no,
                'quantity':         qty,
                'mrp':              mrp,
                'purchase_rate':    purchase_rate,
                'sale_rate':        0,
                'gst_amount':       gst_amount,
                'purchase_cost':    purchase_cost,
                'sales_value':      0,
                'profit':           0,
                'profit_percentage': 0,
            })

        # sort by date desc
        financial_rows.sort(key=lambda x: x['date'], reverse=True)

    # ── Summary ──────────────────────────────────────────────────────────
    total_sales_value  = sum(r['sales_value']   for r in financial_rows)
    total_purchase_cost= sum(r['purchase_cost'] for r in financial_rows if r['type'] == 'Purchase')
    total_gst          = sum(r['gst_amount']    for r in financial_rows)
    total_profit       = sum(r['profit']        for r in financial_rows)
    profit_pct         = (total_profit / total_sales_value * 100) if total_sales_value else 0

    # stock valuation = all purchases - all sales (purchase cost basis)
    stock_valuation = total_purchase_cost - sum(r['purchase_cost'] for r in financial_rows if r['type'] == 'Sale')

    summary = {
        'total_sales_value':  total_sales_value,
        'total_purchase_cost': total_purchase_cost,
        'total_gst':          total_gst,
        'total_profit':       total_profit,
        'profit_percentage':  profit_pct,
        'stock_valuation':    max(0, stock_valuation),
        'total_transactions': len(financial_rows),
    }

    # ── Pagination ───────────────────────────────────────────────────────
    paginator    = Paginator(financial_rows, 50)
    financial_data = paginator.get_page(page_number)

    # Outstanding (all-time, not date-filtered)
    total_receivables = 0
    for inv in SalesInvoiceMaster.objects.all():
        bal = inv.balance_due
        if bal > 0:
            total_receivables += bal

    total_payables = _supplier_outstanding_total()

    context = {
        'title':            'Financial Report',
        'start_date':       start_date,
        'end_date':         end_date,
        'summary':          summary,
        'financial_data':   financial_data,
        'selected_product': product_id_str,
        'product_search':   product_search,
        'total_receivables': total_receivables,
        'total_payables':   total_payables,
        # legacy keys kept for any other template references
        'sales':            total_sales_value,
        'purchases':        total_purchase_cost,
        'net_sales':        total_sales_value,
        'net_purchases':    total_purchase_cost,
        'gross_profit':     total_profit,
    }
    return render(request, 'reports/financial_report.html', context)

@login_required
def get_product_info(request):
    product_id = request.GET.get('product_id')
    batch_no = request.GET.get('batch_no')
    
    if not product_id:
        return JsonResponse({'error': 'Product ID is required'}, status=400)
    
    try:
        product = ProductMaster.objects.get(productid=product_id)
        
        # Get product HSN percent for GST
        product_hsn_percent = product.product_hsn_percent or '0'
        
        response_data = {
            'product_name': product.product_name,
            'product_company': product.product_company,
            'product_packing': product.product_packing,
            'product_hsn_percent': product_hsn_percent,
            'rate_A': 0,
            'rate_B': 0,
            'rate_C': 0,
            'product_expiry': '',
            'batch_stock_available': False,
            'batch_stock_quantity': 0
        }
        
        # If batch number is provided, get batch-specific information
        if batch_no:
            # Get batch-specific rates
            try:
                batch_rate = SaleRateMaster.objects.get(
                    productid=product,
                    product_batch_no=batch_no
                )
                response_data.update({
                    'rate_A': float(batch_rate.rate_A or 0),
                    'rate_B': float(batch_rate.rate_B or 0),
                    'rate_C': float(batch_rate.rate_C or 0)
                })
            except SaleRateMaster.DoesNotExist:
                pass
            
            # Get batch stock and expiry information
            try:
                purchase_record = PurchaseMaster.objects.filter(
                    productid=product,
                    product_batch_no=batch_no
                ).first()
                
                if purchase_record:
                    response_data['product_expiry'] = purchase_record.product_expiry
                    
                    # Check stock availability
                    batch_quantity, batch_free_qty, is_available = get_batch_stock_status(product_id, batch_no)
                    response_data.update({
                        'batch_stock_available': is_available,
                        'batch_stock_quantity': batch_quantity
                    })
            except Exception as e:
                pass
        
        return JsonResponse(response_data)
        
    except ProductMaster.DoesNotExist:
        return JsonResponse({'error': 'Product not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)

@login_required
def get_batch_rates(request):
    product_id = request.GET.get('product_id')
    batch_no = request.GET.get('batch_no')
    
    if not product_id or not batch_no:
        return JsonResponse({
            'success': False,
            'error': 'Product ID and batch number are required'
        })
    
    try:
        # Get batch-specific rates from SaleRateMaster
        try:
            sale_rate = SaleRateMaster.objects.get(
                productid=product_id,
                product_batch_no=batch_no
            )
            rates = {
                'rate_A': float(sale_rate.rate_A or 0),
                'rate_B': float(sale_rate.rate_B or 0),
                'rate_C': float(sale_rate.rate_C or 0)
            }
        except SaleRateMaster.DoesNotExist:
            rates = {
                'rate_A': 0,
                'rate_B': 0,
                'rate_C': 0
            }
        
        return JsonResponse({
            'success': True,
            'rates': rates
        })
        
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e)
        })

@login_required
def get_product_by_barcode(request):
    barcode = request.GET.get('barcode')
    
    if not barcode:
        return JsonResponse({'error': 'Barcode is required'}, status=400)
    
    try:
        product = ProductMaster.objects.get(product_barcode=barcode)
        
        # Get the first available batch for this product
        purchase_record = PurchaseMaster.objects.filter(
            productid=product
        ).first()
        
        if not purchase_record:
            return JsonResponse({
                'error': f'No purchase records found for product {product.product_name}'
            }, status=404)
        
        # Get batch-specific rates if available
        batch_rates = {'rate_a': 0, 'rate_b': 0, 'rate_c': 0}
        try:
            sale_rate = SaleRateMaster.objects.get(
                productid=product,
                product_batch_no=purchase_record.product_batch_no
            )
            batch_rates = {
                'rate_a': float(sale_rate.rate_A or 0),
                'rate_b': float(sale_rate.rate_B or 0),
                'rate_c': float(sale_rate.rate_C or 0)
            }
        except SaleRateMaster.DoesNotExist:
            # Use MRP as fallback
            batch_rates = {
                'rate_a': float(purchase_record.product_MRP or 0),
                'rate_b': float(purchase_record.product_MRP or 0),
                'rate_c': float(purchase_record.product_MRP or 0)
            }
        
        return JsonResponse({
            'success': True,
            'product_id': product.productid,
            'product_name': product.product_name,
            'product_company': product.product_company,
            'batch_no': purchase_record.product_batch_no,
            'expiry': purchase_record.product_expiry,
            'mrp': float(purchase_record.product_MRP or 0),
            **batch_rates
        })
        
    except ProductMaster.DoesNotExist:
        return JsonResponse({
            'success': False,
            'error': f'Product with barcode {barcode} not found'
        }, status=404)
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)

@login_required
def get_product_batch_selector(request):
    product_id = request.GET.get('product_id')
    
    if not product_id:
        return JsonResponse({'error': 'Product ID is required'}, status=400)
    
    try:
        product = ProductMaster.objects.get(productid=product_id)
        
        # Get all unique batches from both purchases and supplier challans
        purchase_batches = PurchaseMaster.objects.filter(
            productid=product
        ).values(
            'product_batch_no',
            'product_expiry', 
            'product_MRP',
            'product_actual_rate',
            'product_free_qty',
            'product_packing'
        ).distinct()
        
        challan_batches = SupplierChallanMaster.objects.filter(
            product_id=product
        ).values(
            'product_batch_no',
            'product_expiry', 
            'product_mrp',
            'product_purchase_rate',
            'product_packing'
        ).distinct()
        
        # Combine batches from both sources
        all_batches = {}
        for batch in purchase_batches:
            key = batch['product_batch_no']
            all_batches[key] = {
                'product_batch_no': batch['product_batch_no'],
                'product_expiry': batch['product_expiry'],
                'product_MRP': batch['product_MRP'],
                'product_actual_rate': batch['product_actual_rate'],
                'product_free_qty': batch.get('product_free_qty', 0),
                'product_packing': batch.get('product_packing', '')
            }
        
        for batch in challan_batches:
            key = batch['product_batch_no']
            if key not in all_batches:
                all_batches[key] = {
                    'product_batch_no': batch['product_batch_no'],
                    'product_expiry': batch['product_expiry'],
                    'product_MRP': batch['product_mrp'],
                    'product_actual_rate': batch['product_purchase_rate'],
                    'product_free_qty': 0,
                    'product_packing': batch.get('product_packing', '')
                }
        
        batches = list(all_batches.values())
        
        # Convert expiry date to MM-YYYY format
        def convert_expiry_to_mmyyyy(expiry_input):
            if not expiry_input:
                return ''
            
            expiry_str = str(expiry_input).strip()
            
            # Handle YYYY-MM-DD format (convert to MM-YYYY)
            if len(expiry_str) == 10 and expiry_str.count('-') == 2:
                parts = expiry_str.split('-')
                if len(parts) == 3 and len(parts[0]) == 4:
                    return f"{parts[1]}-{parts[0]}"
            
            # Handle MM-YYYY format (already correct)
            if len(expiry_str) == 7 and expiry_str.count('-') == 1:
                parts = expiry_str.split('-')
                if len(parts) == 2 and len(parts[0]) == 2 and len(parts[1]) == 4:
                    return expiry_str
            
            # Handle MMYY format (convert to MM-YYYY)
            if len(expiry_str) == 4 and expiry_str.isdigit():
                month = expiry_str[:2]
                year = '20' + expiry_str[2:4]
                return f"{month}-{year}"
            
            return expiry_str
        
        batch_list = []
        for batch in batches:
            batch_no = batch['product_batch_no']
            
            # Use the corrected stock calculation function
            current_stock, current_free_qty, is_available = get_batch_stock_status(product_id, batch_no)
            
            # Only include batches with stock > 0
            if current_stock > 0:
                # Convert expiry to MM-YYYY format
                expiry_mmyyyy = convert_expiry_to_mmyyyy(batch['product_expiry'])
                
                # Get batch-specific rates
                rates = {'rate_A': 0, 'rate_B': 0, 'rate_C': 0}
                try:
                    sale_rate = SaleRateMaster.objects.get(
                        productid=product,
                        product_batch_no=batch_no
                    )
                    rates = {
                        'rate_A': float(sale_rate.rate_A or 0),
                        'rate_B': float(sale_rate.rate_B or 0),
                        'rate_C': float(sale_rate.rate_C or 0)
                    }
                except SaleRateMaster.DoesNotExist:
                    pass
                
                batch_list.append({
                    'batch_no': batch_no,
                    'expiry': expiry_mmyyyy,
                    'stock': current_stock,
                    'mrp': float(batch['product_MRP'] or 0),
                    'purchase_rate': float(batch['product_actual_rate'] or batch['product_MRP'] or 0),
                    'packing': batch.get('product_packing') or product.product_packing or '',
                    'free_qty': current_free_qty,
                    'rate_a': rates['rate_A'],
                    'rate_b': rates['rate_B'],
                    'rate_c': rates['rate_C'],
                    'rates': rates,
                    'is_available': True
                })
        
        # Sort by expiry date (earliest first)
        batch_list.sort(key=lambda x: x['expiry'] if x['expiry'] else '9999-12')
        
        return JsonResponse({
            'success': True,
            'batches': batch_list
        })
        
    except ProductMaster.DoesNotExist:
        return JsonResponse({
            'success': False,
            'error': f'Product with ID {product_id} not found'
        }, status=404)
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)

@login_required
def get_product_batches(request):
    product_id = request.GET.get('product_id')
    
    if not product_id:
        return JsonResponse({'error': 'Product ID is required'}, status=400)
    
    try:
        batches = PurchaseMaster.objects.filter(
            productid=product_id
        ).values_list('product_batch_no', flat=True).distinct()
        
        return JsonResponse({
            'success': True,
            'batches': list(batches)
        })
        
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)

@login_required
def get_batch_details(request):
    product_id = request.GET.get('product_id')
    batch_no = request.GET.get('batch_no')
    
    if not product_id or not batch_no:
        return JsonResponse({'error': 'Product ID and Batch No are required'}, status=400)
    
    try:
        batch = PurchaseMaster.objects.filter(
            productid=product_id,
            product_batch_no=batch_no
        ).first()
        
        if not batch:
            return JsonResponse({
                'success': False,
                'error': 'Batch not found'
            }, status=404)
        
        # Use get_batch_stock_status for accurate stock and free qty calculation
        from .utils import get_batch_stock_status
        current_stock, current_free_qty, is_available = get_batch_stock_status(product_id, batch_no)
        
        # Convert expiry date to MM-YYYY format
        def convert_expiry_to_mmyyyy(expiry_input):
            if not expiry_input:
                return ''
            
            expiry_str = str(expiry_input).strip()
            
            # Handle YYYY-MM-DD format (convert to MM-YYYY)
            if len(expiry_str) == 10 and expiry_str.count('-') == 2:
                parts = expiry_str.split('-')
                if len(parts) == 3 and len(parts[0]) == 4:
                    return f"{parts[1]}-{parts[0]}"
            
            # Handle MM-YYYY format (already correct)
            if len(expiry_str) == 7 and expiry_str.count('-') == 1:
                parts = expiry_str.split('-')
                if len(parts) == 2 and len(parts[0]) == 2 and len(parts[1]) == 4:
                    return expiry_str
            
            # Handle MMYY format (convert to MM-YYYY)
            if len(expiry_str) == 4 and expiry_str.isdigit():
                month = expiry_str[:2]
                year = '20' + expiry_str[2:4]
                return f"{month}-{year}"
            
            return expiry_str
        
        # Convert expiry to MM-YYYY format
        expiry_mmyyyy = convert_expiry_to_mmyyyy(batch.product_expiry)
        
        # Get batch-specific rates
        rates = {'rate_A': 0, 'rate_B': 0, 'rate_C': 0}
        try:
            sale_rate = SaleRateMaster.objects.get(
                productid=product_id,
                product_batch_no=batch_no
            )
            rates = {
                'rate_A': float(sale_rate.rate_A or 0),
                'rate_B': float(sale_rate.rate_B or 0),
                'rate_C': float(sale_rate.rate_C or 0)
            }
        except SaleRateMaster.DoesNotExist:
            pass
        
        return JsonResponse({
            'success': True,
            'batch_no': batch.product_batch_no,
            'expiry': expiry_mmyyyy,
            'mrp': float(batch.product_MRP or 0),
            'purchase_rate': float(batch.product_actual_rate or 0),
            'free_qty': current_free_qty,
            'available_stock': current_stock,
            'rates': rates
        })
        
    except Exception as e:
        print(f"Error in get_batch_details: {e}")
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)

@login_required
def search_products_api(request):
    query = request.GET.get('q', '').strip()
    
    if len(query) < 2:
        return JsonResponse({
            'success': True,
            'products': []
        })
    
    try:
        products = ProductMaster.objects.filter(
            Q(product_name__icontains=query) |
            Q(product_company__icontains=query) |
            Q(product_barcode__icontains=query)
        ).values(
            'productid',
            'product_name',
            'product_company',
            'product_packing'
        )[:10]
        
        return JsonResponse({
            'success': True,
            'products': list(products)
        })
        
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)

@login_required
def get_customer_rate_info(request):
    product_id = request.GET.get('product_id')
    batch_no = request.GET.get('batch_no')
    customer_type = request.GET.get('customer_type')
    
    if not all([product_id, batch_no, customer_type]):
        return JsonResponse({
            'success': False,
            'error': 'Product ID, batch number, and customer type are required'
        }, status=400)
    
    try:
        # Get product details for context
        try:
            product = ProductMaster.objects.get(productid=product_id)
            product_name = product.product_name
        except ProductMaster.DoesNotExist:
            return JsonResponse({
                'success': False,
                'error': f'Product with ID {product_id} not found'
            }, status=404)
        
        # Get batch-specific rates
        batch_rate = None
        try:
            batch_rate = SaleRateMaster.objects.get(
                productid=product_id,
                product_batch_no=batch_no
            )
            print(f"Found batch-specific rates for {product_name} batch {batch_no}: A={batch_rate.rate_A}, B={batch_rate.rate_B}, C={batch_rate.rate_C}")
        except SaleRateMaster.DoesNotExist:
            print(f"No batch-specific rates found for {product_name} batch {batch_no}")
        
        # Get MRP as fallback
        purchase_record = PurchaseMaster.objects.filter(
            productid=product_id,
            product_batch_no=batch_no
        ).first()
        
        mrp = float(purchase_record.product_MRP) if purchase_record and purchase_record.product_MRP else 0.0
        purchase_rate = float(purchase_record.product_actual_rate) if purchase_record and purchase_record.product_actual_rate else mrp
        
        # Determine rates with proper fallback hierarchy
        if batch_rate:
            rate_A = float(batch_rate.rate_A) if batch_rate.rate_A and batch_rate.rate_A > 0 else mrp
            rate_B = float(batch_rate.rate_B) if batch_rate.rate_B and batch_rate.rate_B > 0 else rate_A
            rate_C = float(batch_rate.rate_C) if batch_rate.rate_C and batch_rate.rate_C > 0 else rate_B
        else:
            # No batch rates available, use MRP for all
            rate_A = mrp
            rate_B = mrp
            rate_C = mrp
        
        # Log the rate matching process
        print(f"Rate matching for customer type '{customer_type}':")
        print(f"  Product: {product_name}")
        print(f"  Batch: {batch_no}")
        print(f"  MRP: ₹{mrp}")
        print(f"  Rate A: ₹{rate_A}")
        print(f"  Rate B: ₹{rate_B}")
        print(f"  Rate C: ₹{rate_C}")
        
        response_data = {
            'success': True,
            'rate_A': rate_A,
            'rate_B': rate_B,
            'rate_C': rate_C,
            'mrp': mrp,
            'purchase_rate': purchase_rate,
            'product_name': product_name,
            'batch_no': batch_no,
            'customer_type': customer_type,
            'has_batch_rates': batch_rate is not None,
            'rate_source': 'batch_specific' if batch_rate else 'mrp_fallback'
        }
        
        return JsonResponse(response_data)
        
    except Exception as e:
        print(f"Error in get_customer_rate_info: {str(e)}")
        return JsonResponse({
            'success': False,
            'error': f'Server error: {str(e)}'
        }, status=500)

@login_required
def export_inventory_csv(request):
    return JsonResponse({'status': 'gtt'})

# Finance - Payments
@login_required
def payment_list(request):
        
    search_query = request.GET.get('search', '')
    if search_query:
        payments = payments.filter(
            Q(payment_ref_no__icontains=search_query) |
            Q(payment_mode__icontains=search_query)
        )
    
    paginator = Paginator(payments, 10)
    page_number = request.GET.get('page')
    payments = paginator.get_page(page_number)
    
    context = {
        'payments': payments,
        'search_query': search_query,
        'title': 'Payment List'
    }
    return render(request, 'finance/payment_list.html', context)

@login_required
def add_payment(request):
    if request.method == 'POST':
        form = PaymentForm(request.POST)
        if form.is_valid():
            payment = form.save()
            messages.success(request, f"Payment of ₹{payment.payment_amount} added successfully!")
            return redirect('payment_list')
    else:
        form = PaymentForm()
    
    context = {
        'form': form,
        'title': 'Add Payment'
    }
    return render(request, 'finance/payment_form.html', context)

@login_required
def edit_payment(request, payment_id):
    payment = get_object_or_404(payment_id=payment_id)
    
    if request.method == 'POST':
        form = PaymentForm(request.POST, instance=payment)
        if form.is_valid():
            form.save()
            messages.success(request, "Payment updated successfully!")
            return redirect('payment_list')
    else:
        form = PaymentForm(instance=payment)
    
    context = {
        'form': form,
        'payment': payment,
        'title': 'Edit Payment',
        'is_edit': True
    }
    return render(request, 'finance/payment_form.html', context)

@login_required
def delete_payment(request, pk):
    payment = get_object_or_404(payment_id=pk)
    
    if request.method == 'POST':
        try:
            payment.delete()
            messages.success(request, "Payment deleted successfully!")
        except Exception as e:
            messages.error(request, f"Cannot delete payment. Error: {str(e)}")
        return redirect('payment_list')
    
    context = {
        'payment': payment,
        'title': 'Delete Payment'
    }
    return render(request, 'finance/payment_confirm_delete.html', context)

@login_required
def export_payments_pdf(request):
    from django.http import HttpResponse
    from datetime import datetime
    
    def convert_date_format(date_str):
        """Convert DDMM format to YYYY-MM-DD format"""
        if not date_str:
            return None
        
        # Handle YYYY-MM-DD format (already correct)
        if len(date_str) == 10 and '-' in date_str:
            try:
                return datetime.strptime(date_str, '%Y-%m-%d').date()
            except ValueError:
                pass
        
        # Handle DDMM format
        if len(date_str) == 4 and date_str.isdigit():
            day = int(date_str[:2])
            month = int(date_str[2:4])
            year = datetime.now().year
            try:
                return datetime(year, month, day).date()
            except ValueError:
                return None
        
        # Handle DD/MM format
        if '/' in date_str and len(date_str.split('/')) == 2:
            try:
                day, month = date_str.split('/')
                year = datetime.now().year
                return datetime(year, int(month), int(day)).date()
            except ValueError:
                return None
        
        return None
    
    # Get date filters from request
    start_date_str = request.GET.get('start_date', '')
    end_date_str = request.GET.get('end_date', '')
    
    # Convert dates
    start_date = convert_date_format(start_date_str)
    end_date = convert_date_format(end_date_str)
    
    # Filter payments by date if provided
    if start_date and end_date:
        payments = payments.filter(payment_date__range=[start_date, end_date])
    elif start_date:
        payments = payments.filter(payment_date__gte=start_date)
    elif end_date:
        payments = payments.filter(payment_date__lte=end_date)
    payments = payments[:100]
    
    response = HttpResponse(content_type='text/html')
    response['Content-Disposition'] = 'inline; filename="payments_report.html"'
    
    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>Payments Report</title>
        <style>
            body {{ font-family: Arial, sans-serif; margin: 20px; }}
            table {{ width: 100%; border-collapse: collapse; margin-top: 20px; }}
            th, td {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
            th {{ background-color: #f2f2f2; font-weight: bold; }}
            h1 {{ color: #333; text-align: center; }}
            @media print {{ body {{ margin: 0; }} }}
        </style>
    </head>
    <body>
        <h1>Payments Report</h1>
        <table>
            <thead>
                <tr>
                    <th>Date</th>
                    <th>Amount</th>
                    <th>Mode</th>
                    <th>Reference</th>
                </tr>
            </thead>
            <tbody>
    """
    
    for payment in payments:
        html_content += f"""
                <tr>
                    <td>{payment.payment_date}</td>
                    <td>₹{payment.payment_amount:.2f}</td>
                    <td>{payment.payment_mode}</td>
                    <td>{payment.payment_ref_no or 'N/A'}</td>
                </tr>
        """
    
    html_content += """
            </tbody>
        </table>
        <script>window.print();</script>
    </body>
    </html>
    """
    
    response.write(html_content)
    return response

@login_required
def export_payments_excel(request):
    import csv
    from django.http import HttpResponse
    
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="payments_report.csv"'
    
    writer = csv.writer(response)
    writer.writerow(['Date', 'Amount', 'Mode', 'Reference'])
    
    for payment in payments:
        writer.writerow([
            payment.payment_date,
            payment.payment_amount,
            payment.payment_mode,
            payment.payment_ref_no or 'N/A'
        ])
    
    return response

# Finance - Receipts
@login_required
def receipt_list(request):
    receipts = SalesInvoicePaid.objects.all().order_by('-receipt_date')
    
    search_query = request.GET.get('search', '')
    if search_query:
        receipts = receipts.filter(
            Q(receipt_ref_no__icontains=search_query) |
            Q(receipt_mode__icontains=search_query)
        )
    
    paginator = Paginator(receipts, 10)
    page_number = request.GET.get('page')
    receipts = paginator.get_page(page_number)
    
    context = {
        'receipts': receipts,
        'search_query': search_query,
        'title': 'Receipt List'
    }
    return render(request, 'finance/receipt_list.html', context)

@login_required
@login_required
def edit_receipt(request, pk):
    receipt = get_object_or_404(receipt_id=pk)
    
    if request.method == 'POST':
        form = ReceiptForm(request.POST, instance=receipt)
        if form.is_valid():
            form.save()
            messages.success(request, "Receipt updated successfully!")
            return redirect('receipt_list')
    else:
        form = ReceiptForm(instance=receipt)
    
    context = {
        'form': form,
        'receipt': receipt,
        'title': 'Edit Receipt',
        'is_edit': True
    }
    return render(request, 'finance/receipt_form.html', context)

@login_required
def delete_receipt(request, pk):
    receipt = get_object_or_404(receipt_id=pk)
    
    if request.method == 'POST':
        try:
            receipt.delete()
            messages.success(request, "Receipt deleted successfully!")
        except Exception as e:
            messages.error(request, f"Cannot delete receipt. Error: {str(e)}")
        return redirect('receipt_list')
    
    context = {
        'receipt': receipt,
        'title': 'Delete Receipt'
    }
    return render(request, 'finance/receipt_confirm_delete.html', context)

@login_required
def export_receipts_pdf(request):
    from django.http import HttpResponse
    
    response = HttpResponse(content_type='text/html')
    response['Content-Disposition'] = 'inline; filename="receipts_report.html"'
    
    receipts = SalesInvoicePaid.objects.all()[:100]
    
    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>Receipts Report</title>
        <style>
            body {{ font-family: Arial, sans-serif; margin: 20px; }}
            table {{ width: 100%; border-collapse: collapse; margin-top: 20px; }}
            th, td {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
            th {{ background-color: #f2f2f2; font-weight: bold; }}
            h1 {{ color: #333; text-align: center; }}
            @media print {{ body {{ margin: 0; }} }}
        </style>
    </head>
    <body>
        <h1>Receipts Report</h1>
        <table>
            <thead>
                <tr>
                    <th>Date</th>
                    <th>Amount</th>
                    <th>Mode</th>
                    <th>Reference</th>
                </tr>
            </thead>
            <tbody>
    """
    
    for receipt in receipts:
        html_content += f"""
                <tr>
                    <td>{receipt.receipt_date}</td>
                    <td>₹{receipt.receipt_amount:.2f}</td>
                    <td>{receipt.receipt_mode}</td>
                    <td>{receipt.receipt_ref_no or 'N/A'}</td>
                </tr>
        """
    
    html_content += """
            </tbody>
        </table>
        <script>window.print();</script>
    </body>
    </html>
    """
    
    response.write(html_content)
    return response

@login_required
def export_receipts_excel(request):
    import csv
    from django.http import HttpResponse
    
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="receipts_report.csv"'
    
    writer = csv.writer(response)
    writer.writerow(['Date', 'Amount', 'Mode', 'Reference'])
    
    receipts = SalesInvoicePaid.objects.all()[:100]
    for receipt in receipts:
        writer.writerow([
            receipt.receipt_date,
            receipt.receipt_amount,
            receipt.receipt_mode,
            receipt.receipt_ref_no or 'N/A'
        ])
    
    return response

# Sale Rate Management
@login_required
def sale_rate_list(request):
    rates = SaleRateMaster.objects.select_related('productid').all().order_by('productid__product_name')
    
    search_query = request.GET.get('search', '')
    if search_query:
        rates = rates.filter(
            Q(productid__product_name__icontains=search_query) |
            Q(product_batch_no__icontains=search_query)
        )
    
    paginator = Paginator(rates, 20)
    page_number = request.GET.get('page')
    rates = paginator.get_page(page_number)
    
    context = {
        'rates': rates,
        'search_query': search_query,
        'title': 'Sale Rate List'
    }
    return render(request, 'rates/sale_rate_list.html', context)

@login_required
def add_sale_rate(request):
    if request.method == 'POST':
        form = SaleRateForm(request.POST)
        if form.is_valid():
            rate = form.save()
            messages.success(request, f"Sale rate for {rate.productid.product_name} added successfully!")
            return redirect('sale_rate_list')
    else:
        form = SaleRateForm()
    
    context = {
        'form': form,
        'title': 'Add Sale Rate'
    }
    return render(request, 'rates/sale_rate_form.html', context)

@login_required
def update_sale_rate(request, pk):
    rate = get_object_or_404(SaleRateMaster, id=pk)
    
    if request.method == 'POST':
        form = SaleRateForm(request.POST, instance=rate)
        if form.is_valid():
            form.save()
            messages.success(request, f"Sale rate for {rate.productid.product_name} updated successfully!")
            return redirect('sale_rate_list')
    else:
        form = SaleRateForm(instance=rate)
    
    context = {
        'form': form,
        'rate': rate,
        'title': 'Update Sale Rate',
        'is_edit': True
    }
    return render(request, 'rates/sale_rate_form.html', context)

@login_required
def delete_sale_rate(request, pk):
    rate = get_object_or_404(SaleRateMaster, id=pk)
    
    if request.method == 'POST':
        product_name = rate.productid.product_name
        try:
            rate.delete()
            messages.success(request, f"Sale rate for {product_name} deleted successfully!")
        except Exception as e:
            messages.error(request, f"Cannot delete sale rate. Error: {str(e)}")
        return redirect('sale_rate_list')
    
    context = {
        'rate': rate,
        'title': 'Delete Sale Rate'
    }
    return render(request, 'rates/sale_rate_confirm_delete.html', context)

@login_required
def get_sales_analytics_api(request):
    from datetime import datetime, timedelta
    from django.db.models import Sum, Count
    
    # Get date range (default to last 30 days)
    end_date = datetime.now().date()
    start_date = end_date - timedelta(days=30)
    
    # Get sales data
    sales_data = SalesMaster.objects.filter(
        sales_invoice_no__sales_invoice_date__range=[start_date, end_date]
    ).aggregate(
        total_sales=Sum('sale_total_amount'),
        total_quantity=Sum('sale_quantity'),
        total_invoices=Count('sales_invoice_no', distinct=True)
    )
    
    return JsonResponse({
        'success': True,
        'data': {
            'total_sales': float(sales_data['total_sales'] or 0),
            'total_quantity': float(sales_data['total_quantity'] or 0),
            'total_invoices': sales_data['total_invoices'] or 0,
            'period': f"{start_date} to {end_date}"
        }
    })

@login_required
def export_inventory_pdf(request):
    from django.http import HttpResponse
    from reportlab.pdfgen import canvas
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib import colors
    from reportlab.lib.units import inch
    import io
    from datetime import datetime
    from django.db.models import Sum, Avg, Count

    try:
        # Create PDF buffer
        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=A4, topMargin=0.5*inch, bottomMargin=0.5*inch)
        
        # Create styles
        styles = getSampleStyleSheet()
        story = []

        # Get inventory data with all batches
        from .fast_inventory import FastInventory
        from .year_filter_utils import get_financial_year_dates, get_current_financial_year
        
        search_query = request.GET.get('search', '')
        selected_year = request.session.get('selected_year', get_current_financial_year())
        fy_start, fy_end = get_financial_year_dates(selected_year)
        fy_label = f"{selected_year}-{str(selected_year + 1)[2:]}"
        fy_product_ids = FastInventory.get_fy_product_ids(fy_start, fy_end)
        all_inventory = FastInventory.get_batch_inventory_data(search_query, fy_product_ids=fy_product_ids)
        
        inventory_data = []
        for item in all_inventory:
            inventory_data.append({
                'product_name': item['product_name'],
                'company': item['product_company'],
                'category': item.get('product_packing', 'N/A'),
                'batch_no': item.get('batch_no', 'N/A'),
                'stock': item.get('stock', 0),
                'mrp': item.get('mrp', 0),
                'value': item.get('value', 0)
            })

        # Pharmacy details header
        try:
            pharmacy = Pharmacy_Details.objects.first()
            if pharmacy:
                title_style = styles['Heading1']
                title_style.alignment = 1
                if pharmacy.pharmaname:
                    story.append(Paragraph(pharmacy.pharmaname.upper(), title_style))
                info_style = styles['Normal']
                info_style.alignment = 1
                info_style.fontSize = 9
                pharmacy_info = []
                if pharmacy.proprietorname:
                    pharmacy_info.append(f"Proprietor: {pharmacy.proprietorname}")
                if pharmacy.proprietorcontact:
                    pharmacy_info.append(f"Contact: {pharmacy.proprietorcontact}")
                if pharmacy.proprietoremail:
                    pharmacy_info.append(f"Email: {pharmacy.proprietoremail}")
                if pharmacy.pharmaweburl:
                    pharmacy_info.append(f"Website: {pharmacy.pharmaweburl}")
                if pharmacy_info:
                    story.append(Paragraph(" | ".join(pharmacy_info), info_style))
                story.append(Spacer(1, 0.15*inch))
        except:
            pass
        
        # Title
        title_style = styles['Heading1']
        title_style.alignment = 1
        title = Paragraph("ALL PRODUCTS INVENTORY REPORT", title_style)
        story.append(title)
        
        # Date
        date_style = styles['Normal']
        date_style.alignment = 1
        date_text = Paragraph(f"Generated on: {datetime.now().strftime('%d %B %Y at %H:%M')}", date_style)
        story.append(date_text)
        story.append(Spacer(1, 0.3*inch))

        # Summary Statistics
        total_products = len(inventory_data)
        total_value = sum(item['value'] for item in inventory_data)
        out_of_stock = sum(1 for item in inventory_data if item['stock'] <= 0)
        low_stock = sum(1 for item in inventory_data if 0 < item['stock'] <= 10)
        
        summary_data = [
            ['Total Products', 'Total Inventory Value', 'Out of Stock', 'Low Stock'],
            [
                str(total_products), 
                f"₹{total_value:,.2f}", 
                str(out_of_stock), 
                str(low_stock)
            ]
        ]
        
        summary_table = Table(summary_data, colWidths=[2*inch, 2*inch, 1.5*inch, 1.5*inch])
        summary_table.setStyle(TableStyle([
            ('FONT', (0, 0), (-1, -1), 'Helvetica'),
            ('FONTSIZE', (0, 0), (-1, -1), 9),
            ('BACKGROUND', (0, 0), (-1, 0), colors.lightblue),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('GRID', (0, 0), (-1, -1), 1, colors.black),
        ]))
        story.append(summary_table)
        story.append(Spacer(1, 0.3*inch))

        # Inventory Table
        story.append(Paragraph(f"Inventory Items ({total_products} products)", styles['Heading2']))
        
        table_data = [['Product Name', 'Company', 'Packing', 'Batch No', 'Stock', 'MRP', 'Value']]
        
        # Group by product
        from collections import defaultdict
        product_groups = defaultdict(list)
        for item in inventory_data:
            key = (item['product_name'], item['company'], item['category'])
            product_groups[key].append(item)
        
        for (prod_name, prod_company, prod_packing), batches in sorted(product_groups.items()):
            for idx, item in enumerate(batches):
                if idx == 0:
                    table_data.append([
                        prod_name[:20] + '...' if len(prod_name) > 20 else prod_name,
                        prod_company[:15] + '...' if len(prod_company) > 15 else prod_company,
                        prod_packing[:10] + '...' if len(prod_packing) > 10 else prod_packing,
                        item['batch_no'][:8] + '...' if len(item['batch_no']) > 8 else item['batch_no'],
                        str(int(item['stock'])),
                        f"₹{item['mrp']:.0f}",
                        f"₹{item['value']:.0f}"
                    ])
                else:
                    table_data.append([
                        '',
                        '',
                        '',
                        item['batch_no'][:8] + '...' if len(item['batch_no']) > 8 else item['batch_no'],
                        str(int(item['stock'])),
                        f"₹{item['mrp']:.0f}",
                        f"₹{item['value']:.0f}"
                    ])
        
        if False:  # Skip old loop
            for item in inventory_data:
                table_data.append([
                item['product_name'][:20] + '...' if len(item['product_name']) > 20 else item['product_name'],
                item['company'][:15] + '...' if len(item['company']) > 15 else item['company'],
                item['category'][:10] + '...' if len(item['category']) > 10 else item['category'],
                item['batch_no'][:8] + '...' if len(item['batch_no']) > 8 else item['batch_no'],
                str(int(item['stock'])),
                f"₹{item['mrp']:.0f}",
                f"₹{item['value']:.0f}"
            ])

        # Create table with proper styling
        inventory_table = Table(table_data, repeatRows=1)
        inventory_table.setStyle(TableStyle([
            # Header style
            ('FONT', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 8),
            ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
            
            # Data rows style
            ('FONT', (0, 1), (-1, -1), 'Helvetica'),
            ('FONTSIZE', (0, 1), (-1, -1), 7),
            ('ALIGN', (0, 1), (-1, -1), 'LEFT'),
            ('ALIGN', (4, 1), (6, -1), 'RIGHT'),  # Align numeric columns right
            
            # Grid and alternating colors
            ('GRID', (0, 0), (-1, -1), 0.5, colors.black),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.lightgrey]),
        ]))

        story.append(inventory_table)

        # Build PDF
        doc.build(story)

        buffer.seek(0)
        response = HttpResponse(buffer, content_type='application/pdf')
        response['Content-Disposition'] = 'attachment; filename="inventory_report.pdf"'
        return response
        
    except Exception as e:
        # Return error response
        return HttpResponse(f"Error generating PDF: {str(e)}", status=500)



@login_required
def export_inventory_excel(request):
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill
    from django.http import HttpResponse
    from io import BytesIO
    
    wb = Workbook()
    ws = wb.active
    ws.title = 'Inventory Report'
    
    row = 1
    # Pharmacy details
    try:
        pharmacy = Pharmacy_Details.objects.first()
        if pharmacy:
            if pharmacy.pharmaname:
                ws.merge_cells(f'A{row}:G{row}')
                ws[f'A{row}'] = pharmacy.pharmaname.upper()
                ws[f'A{row}'].font = Font(bold=True, size=14)
                ws[f'A{row}'].alignment = Alignment(horizontal='center')
                row += 1
            pharmacy_info = []
            if pharmacy.proprietorname:
                pharmacy_info.append(f"Proprietor: {pharmacy.proprietorname}")
            if pharmacy.proprietorcontact:
                pharmacy_info.append(f"Contact: {pharmacy.proprietorcontact}")
            if pharmacy.proprietoremail:
                pharmacy_info.append(f"Email: {pharmacy.proprietoremail}")
            if pharmacy.pharmaweburl:
                pharmacy_info.append(f"Website: {pharmacy.pharmaweburl}")
            if pharmacy_info:
                ws.merge_cells(f'A{row}:G{row}')
                ws[f'A{row}'] = " | ".join(pharmacy_info)
                ws[f'A{row}'].font = Font(size=10)
                ws[f'A{row}'].alignment = Alignment(horizontal='center')
                row += 1
            row += 1
    except:
        pass
    
    # Title
    ws.merge_cells(f'A{row}:G{row}')
    ws[f'A{row}'] = 'ALL PRODUCTS INVENTORY REPORT'
    ws[f'A{row}'].font = Font(bold=True, size=12)
    ws[f'A{row}'].alignment = Alignment(horizontal='center')
    row += 2
    
    # Headers
    headers = ['Product Name', 'Company', 'Category', 'Batch No', 'Stock', 'MRP', 'Value']
    for col, header in enumerate(headers, 1):
        ws.cell(row=row, column=col, value=header)
        ws.cell(row=row, column=col).font = Font(bold=True, color='FFFFFF')
        ws.cell(row=row, column=col).fill = PatternFill(start_color='366092', end_color='366092', fill_type='solid')
        ws.cell(row=row, column=col).alignment = Alignment(horizontal='center')
    row += 1
    
    # Data
    # Get all batches
    from .fast_inventory import FastInventory
    from collections import defaultdict
    from .year_filter_utils import get_financial_year_dates, get_current_financial_year
    
    search_query = request.GET.get('search', '')
    selected_year = request.session.get('selected_year', get_current_financial_year())
    fy_start, fy_end = get_financial_year_dates(selected_year)
    fy_label = f"{selected_year}-{str(selected_year + 1)[2:]}"
    fy_product_ids = FastInventory.get_fy_product_ids(fy_start, fy_end)
    all_inventory = FastInventory.get_batch_inventory_data(search_query, fy_product_ids=fy_product_ids)
    
    # Group by product
    product_groups = defaultdict(list)
    for item in all_inventory:
        key = (item['product_name'], item['product_company'], item.get('product_packing', 'N/A'))
        product_groups[key].append(item)
    
    for (prod_name, prod_company, prod_packing), batches in sorted(product_groups.items()):
        for idx, item in enumerate(batches):
            if idx == 0:
                ws.cell(row=row, column=1, value=prod_name)
                ws.cell(row=row, column=2, value=prod_company)
                ws.cell(row=row, column=3, value=prod_packing)
            else:
                ws.cell(row=row, column=1, value='')
                ws.cell(row=row, column=2, value='')
                ws.cell(row=row, column=3, value='')
            
            ws.cell(row=row, column=4, value=item.get('batch_no', 'N/A'))
            ws.cell(row=row, column=5, value=int(item.get('stock', 0)))
            ws.cell(row=row, column=6, value=item.get('mrp', 0))
            ws.cell(row=row, column=7, value=item.get('value', 0))
            row += 1
    
    if False:  # Skip old code
        products = ProductMaster.objects.all()[:100]
        for product in products:
            stock_info = get_stock_status(product.productid)
            batch = PurchaseMaster.objects.filter(productid=product.productid).first()
            ws.cell(row=row, column=1, value=product.product_name)
        ws.cell(row=row, column=2, value=product.product_company)
        ws.cell(row=row, column=3, value=product.product_category or 'N/A')
        ws.cell(row=row, column=4, value=batch.product_batch_no if batch else 'N/A')
        ws.cell(row=row, column=5, value=stock_info['current_stock'])
        ws.cell(row=row, column=6, value=stock_info.get('avg_mrp', 0))
        ws.cell(row=row, column=7, value=stock_info['current_stock'] * stock_info.get('avg_mrp', 0))
        row += 1
    
    # Auto-adjust columns
    for col in range(1, 8):
        ws.column_dimensions[chr(64+col)].width = 20
    
    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    
    response = HttpResponse(buffer.read(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename="inventory_report.xlsx"'
    return response

@login_required
def export_sales_pdf(request):
    from django.http import HttpResponse
    from reportlab.pdfgen import canvas
    from reportlab.lib.pagesizes import A4, letter
    from reportlab.lib.units import inch
    from reportlab.lib import colors
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from datetime import datetime, date
    from .sales_analytics import SalesAnalytics
    import io
    import os

    # Get date range
    start_date_str = request.GET.get('start_date', '')
    end_date_str = request.GET.get('end_date', '')
    
    # Parse dates - default to current month if no dates provided
    today = date.today()
    try:
        if start_date_str:
            if len(start_date_str) == 4:  # DDMM format
                day = int(start_date_str[:2])
                month = int(start_date_str[2:4])
                year = today.year
                start_date = date(year, month, day)
            else:
                start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        else:
            start_date = today.replace(day=1)
            
        if end_date_str:
            if len(end_date_str) == 4:  # DDMM format
                day = int(end_date_str[:2])
                month = int(end_date_str[2:4])
                year = today.year
                end_date = date(year, month, day)
            else:
                end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
        else:
            end_date = today
    except (ValueError, TypeError):
        start_date = today.replace(day=1)
        end_date = today

    # Use SalesAnalytics for accurate calculations
    analytics = SalesAnalytics(start_date, end_date)
    report_data = analytics.get_comprehensive_report()
    
    # Extract data from analytics
    core_metrics = report_data['core_metrics']
    invoice_analysis = report_data['invoice_analysis']
    realtime_stats = report_data['realtime_stats']
    
    total_sales = core_metrics['total_sales']
    total_received = core_metrics['total_received']
    total_pending = core_metrics['total_pending']
    total_invoices = core_metrics['total_invoices']
    collection_rate = core_metrics['collection_rate']
    
    paid_invoices = invoice_analysis['paid_invoices']
    partial_paid = invoice_analysis['partial_paid']
    unpaid_invoices = invoice_analysis['unpaid_invoices']
    
    unique_customers = realtime_stats['unique_customers']
    total_products_sold = realtime_stats['total_products_sold']
    
    # Get sales invoices and top products
    sales_invoices = report_data['invoices'][:20]  # Limit for PDF
    product_sales = report_data['product_analytics'][:10]
    customer_sales = report_data['customer_analytics'][:10]

    # Create PDF buffer
    buffer = io.BytesIO()
    
    # Register custom fonts with pdfmetrics
    try:
        # Try to register Arial font if available
        pdfmetrics.registerFont(TTFont('Arial', 'arial.ttf'))
        pdfmetrics.registerFont(TTFont('Arial-Bold', 'arialbd.ttf'))
        title_font = 'Arial-Bold'
        body_font = 'Arial'
    except:
        # Fallback to built-in fonts
        title_font = 'Helvetica-Bold'
        body_font = 'Helvetica'
    
    # Create document with custom styling
    doc = SimpleDocTemplate(
        buffer, 
        pagesize=A4,
        rightMargin=0.5*inch,
        leftMargin=0.5*inch,
        topMargin=0.7*inch,
        bottomMargin=0.5*inch
    )
    
    # Create custom styles
    styles = getSampleStyleSheet()
    
    # Enhanced title style
    title_style = ParagraphStyle(
        'CustomTitle',
        parent=styles['Heading1'],
        fontSize=20,
        spaceAfter=30,
        alignment=1,  # Center
        textColor=colors.HexColor('#1e40af'),
        fontName=title_font
    )
    
    # Enhanced subtitle style
    subtitle_style = ParagraphStyle(
        'CustomSubtitle',
        parent=styles['Normal'],
        fontSize=12,
        spaceAfter=20,
        alignment=1,  # Center
        textColor=colors.HexColor('#64748b'),
        fontName=body_font
    )
    
    # Section header style
    section_style = ParagraphStyle(
        'SectionHeader',
        parent=styles['Heading2'],
        fontSize=14,
        spaceAfter=12,
        spaceBefore=20,
        textColor=colors.HexColor('#374151'),
        fontName=title_font
    )
    
    # Build PDF content
    story = []
    
    # Title and header
    story.append(Paragraph("📊 Enhanced Sales Analytics Report", title_style))
    story.append(Paragraph(
        f"Period: {start_date.strftime('%d %B %Y')} to {end_date.strftime('%d %B %Y')}<br/>"
        f"Generated: {datetime.now().strftime('%d %B %Y at %H:%M')}", 
        subtitle_style
    ))
    
    # Summary statistics table
    summary_data = [
        ['Metric', 'Value'],
        ['Total Sales', f"₹{total_sales:,.0f}"],
        ['Amount Received', f"₹{total_received:,.0f}"],
        ['Amount Pending', f"₹{total_pending:,.0f}"],
        ['Total Invoices', str(total_invoices)],
        ['Customers Served', str(unique_customers)],
        ['Products Sold', f"{total_products_sold:,.0f}"],
        ['Collection Rate', f"{collection_rate:.1f}%"]
    ]
    
    summary_table = Table(summary_data, colWidths=[3*inch, 2*inch])
    summary_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#f1f5f9')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.HexColor('#374151')),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('FONTNAME', (0, 0), (-1, 0), title_font),
        ('FONTSIZE', (0, 0), (-1, 0), 12),
        ('FONTNAME', (0, 1), (-1, -1), body_font),
        ('FONTSIZE', (0, 1), (-1, -1), 10),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
        ('GRID', (0, 0), (-1, -1), 1, colors.HexColor('#e2e8f0')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8fafc')])
    ]))
    
    story.append(summary_table)
    story.append(Spacer(1, 20))
    
    # Invoice status breakdown
    status_data = [
        ['Invoice Status', 'Count'],
        ['Paid Invoices', str(paid_invoices)],
        ['Partial Paid', str(partial_paid)],
        ['Unpaid Invoices', str(unpaid_invoices)]
    ]
    
    status_table = Table(status_data, colWidths=[3*inch, 2*inch])
    status_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#dcfce7')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.HexColor('#166534')),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('FONTNAME', (0, 0), (-1, 0), title_font),
        ('FONTSIZE', (0, 0), (-1, 0), 12),
        ('FONTNAME', (0, 1), (-1, -1), body_font),
        ('FONTSIZE', (0, 1), (-1, -1), 10),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
        ('GRID', (0, 0), (-1, -1), 1, colors.HexColor('#e2e8f0'))
    ]))
    
    story.append(status_table)
    story.append(Spacer(1, 20))
    
    # Sales invoices section
    if sales_invoices:
        story.append(Paragraph(f"Sales Invoices (Top {len(sales_invoices)})", section_style))
        
        invoice_data = [['Invoice No', 'Date', 'Customer', 'Total', 'Paid', 'Balance', 'Status']]
        
        for invoice in sales_invoices:
            invoice_total = invoice['sales_invoice_total']
            balance = invoice_total - invoice['sales_invoice_paid']
            
            if invoice['sales_invoice_paid'] >= invoice_total:
                status = 'Paid'
            elif invoice['sales_invoice_paid'] > 0:
                status = 'Partial'
            else:
                status = 'Unpaid'
            
            invoice_data.append([
                str(invoice['sales_invoice_no']),
                invoice['sales_invoice_date'].strftime('%d-%m-%Y'),
                (invoice['customer_name'] or 'N/A')[:15],
                f"₹{invoice_total:,.0f}",
                f"₹{invoice['sales_invoice_paid']:,.0f}",
                f"₹{balance:,.0f}",
                status
            ])
        
        invoice_table = Table(invoice_data, repeatRows=1)
        invoice_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#3b82f6')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('FONTNAME', (0, 0), (-1, 0), title_font),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('FONTNAME', (0, 1), (-1, -1), body_font),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#e2e8f0')),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8fafc')])
        ]))
        
        story.append(invoice_table)
        story.append(Spacer(1, 20))
    
    # Top products section
    if product_sales:
        story.append(Paragraph("Top Products by Sales", section_style))
        
        product_data = [['Product', 'Company', 'Quantity', 'Amount', 'Avg Rate']]
        
        for product in product_sales:
            product_data.append([
                (product['productid__product_name'] or 'N/A')[:20],
                (product['productid__product_company'] or 'N/A')[:15],
                f"{product['total_quantity']:,.0f}",
                f"₹{product['total_amount']:,.0f}",
                f"₹{(product['avg_rate'] or 0):,.0f}"
            ])
        
        product_table = Table(product_data, repeatRows=1)
        product_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#10b981')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('FONTNAME', (0, 0), (-1, 0), title_font),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('FONTNAME', (0, 1), (-1, -1), body_font),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#e2e8f0')),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f0fdf4')])
        ]))
        
        story.append(product_table)
    
    # Build PDF
    doc.build(story)
    
    # Return PDF response
    buffer.seek(0)
    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="enhanced_sales_analytics.pdf"'
    return response

# @login_required
# def export_sales_pdf(request):
#     from django.http import HttpResponse
#     from datetime import datetime
#     from .sales_analytics import SalesAnalytics
    
#     # Get date range
#     start_date_str = request.GET.get('start_date', '')
#     end_date_str = request.GET.get('end_date', '')
    
#     today = datetime.now().date()
#     try:
#         start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date() if start_date_str else today.replace(day=1)
#         end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date() if end_date_str else today
#     except ValueError:
#         start_date = today.replace(day=1)
#         end_date = today
    
#     # Get analytics data
#     analytics = SalesAnalytics(start_date, end_date)
#     report_data = analytics.get_comprehensive_report()
    
#     response = HttpResponse(content_type='text/html')
#     response['Content-Disposition'] = 'inline; filename="enhanced_sales_analytics.html"'
    
#     html_content = f"""
#     <!DOCTYPE html>
#     <html>
#     <head>
#         <title>Enhanced Sales Analytics Report</title>
#         <style>
#             body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; margin: 0; padding: 20px; background: #f8fafc; }}
#             .container {{ max-width: 1200px; margin: 0 auto; background: white; padding: 30px; border-radius: 10px; box-shadow: 0 4px 6px rgba(0,0,0,0.1); }}
#             .header {{ text-align: center; margin-bottom: 40px; padding: 20px; background: linear-gradient(135deg, #2563eb, #3b82f6); color: white; border-radius: 8px; }}
#             .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 20px; margin: 30px 0; }}
#             .kpi-card {{ background: #f8fafc; padding: 20px; border-radius: 8px; text-align: center; border-left: 4px solid #2563eb; }}
#             .kpi-value {{ font-size: 2rem; font-weight: bold; color: #1e293b; margin: 10px 0; }}
#             .kpi-label {{ color: #64748b; font-size: 0.9rem; text-transform: uppercase; }}
#             table {{ width: 100%; border-collapse: collapse; margin: 20px 0; }}
#             th, td {{ padding: 12px; text-align: left; border-bottom: 1px solid #e2e8f0; }}
#             th {{ background: #f1f5f9; font-weight: 600; color: #374151; }}
#             .section-title {{ font-size: 1.5rem; font-weight: 600; color: #1e293b; margin: 30px 0 15px 0; border-bottom: 2px solid #e2e8f0; padding-bottom: 10px; }}
#             .status-paid {{ background: #dcfce7; color: #166534; padding: 4px 8px; border-radius: 4px; font-size: 0.8rem; }}
#             .status-pending {{ background: #fef3c7; color: #92400e; padding: 4px 8px; border-radius: 4px; font-size: 0.8rem; }}
#             @media print {{ body {{ background: white; }} .container {{ box-shadow: none; }} }}
#         </style>
#     </head>
#     <body>
#         <div class="container">
#             <div class="header">
#                 <h1>Enhanced Sales Analytics Report</h1>
#                 <p>Period: {start_date.strftime('%d %B %Y')} to {end_date.strftime('%d %B %Y')}</p>
#                 <p>Generated: {datetime.now().strftime('%d %B %Y at %H:%M')}</p>
#             </div>
            
#             <div class="kpi-grid">
#                 <div class="kpi-card">
#                     <div class="kpi-value">₹{report_data['core_metrics']['total_sales']:,.0f}</div>
#                     <div class="kpi-label">Total Sales</div>
#                 </div>
#                 <div class="kpi-card">
#                     <div class="kpi-value">₹{report_data['core_metrics']['total_received']:,.0f}</div>
#                     <div class="kpi-label">Amount Received</div>
#                 </div>
#                 <div class="kpi-card">
#                     <div class="kpi-value">₹{report_data['core_metrics']['total_pending']:,.0f}</div>
#                     <div class="kpi-label">Amount Pending</div>
#                 </div>
#                 <div class="kpi-card">
#                     <div class="kpi-value">{report_data['core_metrics']['total_invoices']}</div>
#                     <div class="kpi-label">Total Invoices</div>
#                 </div>
#                 <div class="kpi-card">
#                     <div class="kpi-value">{report_data['realtime_stats']['unique_customers']}</div>
#                     <div class="kpi-label">Customers Served</div>
#                 </div>
#                 <div class="kpi-card">
#                     <div class="kpi-value">{report_data['realtime_stats']['total_products_sold']:,.0f}</div>
#                     <div class="kpi-label">Products Sold</div>
#                 </div>
#             </div>
            
#             <h2 class="section-title">Sales Invoices ({len(analytics.invoices)} invoices)</h2>
#             <table>
#                 <thead>
#                     <tr>
#                         <th>Invoice No</th>
#                         <th>Date</th>
#                         <th>Customer</th>
#                         <th>Type</th>
#                         <th>Total</th>
#                         <th>Paid</th>
#                         <th>Balance</th>
#                         <th>Status</th>
#                     </tr>
#                 </thead>
#                 <tbody>
#     """
    
#     for invoice in analytics.invoices:
#         balance = invoice.sales_invoice_total - invoice.sales_invoice_paid
#         if balance <= 0:
#             status = '<span class="status-paid">Paid</span>'
#         else:
#             status = '<span class="status-pending">Pending</span>'
        
#         html_content += f"""
#                     <tr>
#                         <td>{invoice.sales_invoice_no}</td>
#                         <td>{invoice.sales_invoice_date.strftime('%d-%m-%Y')}</td>
#                         <td>{invoice.customerid.customer_name}</td>
#                         <td>{invoice.customerid.customer_type}</td>
#                         <td>₹{invoice.sales_invoice_total:,.2f}</td>
#                         <td>₹{invoice.sales_invoice_paid:,.2f}</td>
#                         <td>₹{balance:,.2f}</td>
#                         <td>{status}</td>
#                     </tr>
#         """
    
#     html_content += f"""
#                 </tbody>
#             </table>
            
#             <h2 class="section-title">Top Products</h2>
#             <table>
#                 <thead>
#                     <tr>
#                         <th>Product</th>
#                         <th>Company</th>
#                         <th>Quantity</th>
#                         <th>Amount</th>
#                         <th>Avg Rate</th>
#                     </tr>
#                 </thead>
#                 <tbody>
#     """
    
#     for product in report_data['top_performers']['top_products'][:10]:
#         html_content += f"""
#                     <tr>
#                         <td>{product['productid__product_name']}</td>
#                         <td>{product['productid__product_company']}</td>
#                         <td>{product['total_quantity']:,.0f}</td>
#                         <td>₹{product['total_amount']:,.2f}</td>
#                         <td>₹{product['avg_rate']:,.2f}</td>
#                     </tr>
#         """
    
#     html_content += """
#                 </tbody>
#             </table>
#         </div>
#         <script>window.print();</script>
#     </body>
#     </html>
#     """
    
#     response.write(html_content)
#     return response

# @login_required
# def export_sales_excel(request):
#     import csv
#     from django.http import HttpResponse
#     from datetime import datetime
#     from .sales_analytics import SalesAnalytics
    
#     # Get date range
#     start_date_str = request.GET.get('start_date', '')
#     end_date_str = request.GET.get('end_date', '')
    
#     today = datetime.now().date()
#     try:
#         start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date() if start_date_str else today.replace(day=1)
#         end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date() if end_date_str else today
#     except ValueError:
#         start_date = today.replace(day=1)
#         end_date = today
    
#     # Get analytics data
#     analytics = SalesAnalytics(start_date, end_date)
#     report_data = analytics.get_comprehensive_report()
    
#     response = HttpResponse(content_type='text/csv')
#     response['Content-Disposition'] = 'attachment; filename="enhanced_sales_analytics.csv"'
    
#     writer = csv.writer(response)
    
#     # Header
#     writer.writerow(['Enhanced Sales Analytics Report'])
#     writer.writerow([f'Period: {start_date.strftime("%d %B %Y")} to {end_date.strftime("%d %B %Y")}'])
#     writer.writerow([f'Generated: {datetime.now().strftime("%d %B %Y at %H:%M")}'])
#     writer.writerow([])
    
#     # KPI Summary
#     writer.writerow(['KEY PERFORMANCE INDICATORS'])
#     writer.writerow(['Metric', 'Value'])
#     writer.writerow(['Total Sales', f"₹{report_data['core_metrics']['total_sales']:,.2f}"])
#     writer.writerow(['Amount Received', f"₹{report_data['core_metrics']['total_received']:,.2f}"])
#     writer.writerow(['Amount Pending', f"₹{report_data['core_metrics']['total_pending']:,.2f}"])
#     writer.writerow(['Total Invoices', report_data['core_metrics']['total_invoices']])
#     writer.writerow(['Collection Rate', f"{report_data['core_metrics']['collection_rate']:.1f}%"])
#     writer.writerow(['Unique Customers', report_data['realtime_stats']['unique_customers']])
#     writer.writerow(['Products Sold', f"{report_data['realtime_stats']['total_products_sold']:,.0f}"])
#     writer.writerow(['Total Discount Given', f"₹{report_data['realtime_stats']['total_discount_given']:,.2f}"])
#     writer.writerow([])
    
#     # Sales Invoices
#     writer.writerow(['SALES INVOICES'])
#     writer.writerow(['Invoice No', 'Date', 'Customer', 'Type', 'Total', 'Paid', 'Balance', 'Status'])
    
#     for invoice in analytics.invoices:
#         balance = invoice.sales_invoice_total - invoice.sales_invoice_paid
#         status = "Paid" if balance <= 0 else "Pending"
        
#         writer.writerow([
#             invoice.sales_invoice_no,
#             invoice.sales_invoice_date.strftime('%d-%m-%Y'),
#             invoice.customerid.customer_name,
#             invoice.customerid.customer_type,
#             f"₹{invoice.sales_invoice_total:,.2f}",
#             f"₹{invoice.sales_invoice_paid:,.2f}",
#             f"₹{balance:,.2f}",
#             status
#         ])
    
#     writer.writerow([])
    
#     # Top Products
#     writer.writerow(['TOP PRODUCTS'])
#     writer.writerow(['Product', 'Company', 'Quantity', 'Amount', 'Avg Rate', 'Invoices'])
    
#     for product in report_data['top_performers']['top_products'][:15]:
#         writer.writerow([
#             product['productid__product_name'],
#             product['productid__product_company'],
#             f"{product['total_quantity']:,.0f}",
#             f"₹{product['total_amount']:,.2f}",
#             f"₹{product['avg_rate']:,.2f}",
#             product['invoice_count']
#         ])
    
#     writer.writerow([])
    
#     # Top Customers
#     writer.writerow(['TOP CUSTOMERS'])
#     writer.writerow(['Customer', 'Type', 'Amount', 'Invoices', 'Avg Invoice', 'Last Purchase'])
    
#     for customer in report_data['top_performers']['top_customers'][:15]:
#         writer.writerow([
#             customer['sales_invoice_no__customerid__customer_name'],
#             customer['sales_invoice_no__customerid__customer_type'],
#             f"₹{customer['total_amount']:,.2f}",
#             customer['invoice_count'],
#             f"₹{customer['avg_invoice_value']:,.2f}",
#             customer['last_purchase_date'].strftime('%d-%m-%Y') if customer['last_purchase_date'] else 'N/A'
#         ])
    
#     return response


# def export_sales_excel(request):
#     from django.http import HttpResponse
#     from datetime import datetime, date
#     from django.db.models import Sum, Count, Avg, Max  # Added Max import here
#     from .models import SalesInvoiceMaster, SalesMaster, CustomerMaster
#     from openpyxl import Workbook
#     from openpyxl.styles import Font, Alignment, PatternFill
#     from openpyxl.utils import get_column_letter
#     import calendar

#     # Get date range
#     start_date_str = request.GET.get('start_date', '')
#     end_date_str = request.GET.get('end_date', '')
    
#     # Parse dates
#     today = date.today()
#     try:
#         if start_date_str:
#             if len(start_date_str) == 4:  # DDMM format
#                 day = int(start_date_str[:2])
#                 month = int(start_date_str[2:4])
#                 year = today.year
#                 start_date = date(year, month, day)
#             else:
#                 start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
#         else:
#             start_date = today.replace(day=1)
            
#         if end_date_str:
#             if len(end_date_str) == 4:  # DDMM format
#                 day = int(end_date_str[:2])
#                 month = int(end_date_str[2:4])
#                 year = today.year
#                 end_date = date(year, month, day)
#             else:
#                 end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
#         else:
#             end_date = today
#     except (ValueError, TypeError):
#         today = date.today()
#         start_date = today.replace(day=1)
#         end_date = today

#     # Get data directly from database
#     sales_invoices = SalesInvoiceMaster.objects.filter(
#         sales_invoice_date__range=[start_date, end_date]
#     ).select_related('customerid')
    
#     # Calculate metrics
#     total_sales = 0
#     total_received = 0
#     for invoice in sales_invoices:
#         invoice_total = SalesMaster.objects.filter(
#             sales_invoice_no=invoice
#         ).aggregate(total=Sum('sale_total_amount'))['total'] or 0
#         total_sales += invoice_total
#         total_received += invoice.sales_invoice_paid
    
#     total_pending = total_sales - total_received
#     total_invoices = sales_invoices.count()
    
#     # Get product sales data
#     product_sales = SalesMaster.objects.filter(
#         sales_invoice_no__in=sales_invoices
#     ).values(
#         'productid__product_name', 
#         'productid__product_company'
#     ).annotate(
#         total_quantity=Sum('sale_quantity'),
#         total_amount=Sum('sale_total_amount'),
#         avg_rate=Avg('sale_rate'),
#         invoice_count=Count('sales_invoice_no', distinct=True)
#     ).order_by('-total_amount')
    
#     # Get customer sales data - NOW USING Max WHICH IS IMPORTED
#     customer_sales = SalesInvoiceMaster.objects.filter(
#         sales_invoice_date__range=[start_date, end_date]
#     ).values(
#         'customerid__customer_name',
#         'customerid__customer_type'
#     ).annotate(
#         total_amount=Sum('salesmaster__sale_total_amount'),
#         invoice_count=Count('sales_invoice_no'),
#         avg_invoice_value=Avg('salesmaster__sale_total_amount'),
#         last_purchase_date=Max('sales_invoice_date')  # This now works
#     ).order_by('-total_amount')

#     # Get unique customers count
#     unique_customers = sales_invoices.values('customerid').distinct().count()
    
#     # Get total products sold
#     total_products_sold = SalesMaster.objects.filter(
#         sales_invoice_no__in=sales_invoices
#     ).aggregate(total=Sum('sale_quantity'))['total'] or 0

#     # Create Excel workbook
#     wb = Workbook()
    
#     # Remove default sheet
#     wb.remove(wb.active)
    
#     # Define styles
#     header_font = Font(name='Arial', size=12, bold=True, color='FFFFFF')
#     normal_font = Font(name='Arial', size=10)
#     title_font = Font(name='Arial', size=14, bold=True)
#     header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
#     currency_format = '"₹"#,##0.00'
    
#     # Summary Sheet
#     ws_summary = wb.create_sheet("Summary")
    
#     # Title
#     ws_summary.merge_cells('A1:H1')
#     ws_summary['A1'] = "Enhanced Sales Analytics Report"
#     ws_summary['A1'].font = title_font
#     ws_summary['A1'].alignment = Alignment(horizontal='center')
    
#     ws_summary['A2'] = f"Period: {start_date.strftime('%d %B %Y')} to {end_date.strftime('%d %B %Y')}"
#     ws_summary['A3'] = f"Generated: {datetime.now().strftime('%d %B %Y at %H:%M')}"
    
#     # KPI Section
#     ws_summary['A5'] = "KEY PERFORMANCE INDICATORS"
#     ws_summary['A5'].font = Font(name='Arial', size=12, bold=True)
    
#     kpi_data = [
#         ['Metric', 'Value'],
#         ['Total Sales', total_sales],
#         ['Amount Received', total_received],
#         ['Amount Pending', total_pending],
#         ['Total Invoices', total_invoices],
#         ['Collection Rate', f"{(total_received/total_sales*100) if total_sales > 0 else 0:.1f}%"],
#         ['Unique Customers', unique_customers],
#         ['Products Sold', total_products_sold],
#     ]
    
#     for row_num, row_data in enumerate(kpi_data, 6):
#         for col_num, cell_value in enumerate(row_data, 1):
#             cell = ws_summary.cell(row=row_num, column=col_num)
#             cell.value = cell_value
#             if row_num == 6:  # Header row
#                 cell.font = header_font
#                 cell.fill = header_fill
#                 cell.alignment = Alignment(horizontal='center')
#             else:
#                 cell.font = normal_font
#             if col_num == 2 and row_num > 6 and row_num < 10:  # Currency values (rows 7-9)
#                 if row_num in [7, 8, 9]:  # Sales, Received, Pending
#                     cell.number_format = currency_format

#     # Sales Invoices Sheet
#     ws_invoices = wb.create_sheet("Sales Invoices")
    
#     invoice_headers = ['Invoice No', 'Date', 'Customer', 'Type', 'Total Amount', 'Paid Amount', 'Balance', 'Status']
#     for col_num, header in enumerate(invoice_headers, 1):
#         cell = ws_invoices.cell(row=1, column=col_num)
#         cell.value = header
#         cell.font = header_font
#         cell.fill = header_fill
#         cell.alignment = Alignment(horizontal='center')
    
#     for row_num, invoice in enumerate(sales_invoices, 2):
#         invoice_total = SalesMaster.objects.filter(sales_invoice_no=invoice).aggregate(total=Sum('sale_total_amount'))['total'] or 0
#         balance = invoice_total - invoice.sales_invoice_paid
#         status = "Paid" if invoice.sales_invoice_paid >= invoice_total else "Partial" if invoice.sales_invoice_paid > 0 else "Unpaid"
        
#         invoice_data = [
#             invoice.sales_invoice_no,
#             invoice.sales_invoice_date,
#             invoice.customerid.customer_name,
#             invoice.customerid.customer_type,
#             invoice_total,
#             invoice.sales_invoice_paid,
#             balance,
#             status
#         ]
        
#         for col_num, cell_value in enumerate(invoice_data, 1):
#             cell = ws_invoices.cell(row=row_num, column=col_num)
#             cell.value = cell_value
#             cell.font = normal_font
#             if col_num in [5, 6, 7]:  # Currency columns
#                 cell.number_format = currency_format

#     # Top Products Sheet
#     ws_products = wb.create_sheet("Top Products")
    
#     product_headers = ['Product', 'Company', 'Quantity', 'Amount', 'Avg Rate', 'Invoices']
#     for col_num, header in enumerate(product_headers, 1):
#         cell = ws_products.cell(row=1, column=col_num)
#         cell.value = header
#         cell.font = header_font
#         cell.fill = header_fill
#         cell.alignment = Alignment(horizontal='center')
    
#     for row_num, product in enumerate(product_sales[:20], 2):
#         product_data = [
#             product['productid__product_name'] or 'N/A',
#             product['productid__product_company'] or 'N/A',
#             product['total_quantity'],
#             product['total_amount'],
#             product['avg_rate'] or 0,
#             product['invoice_count']
#         ]
        
#         for col_num, cell_value in enumerate(product_data, 1):
#             cell = ws_products.cell(row=row_num, column=col_num)
#             cell.value = cell_value
#             cell.font = normal_font
#             if col_num in [4, 5]:  # Currency columns
#                 cell.number_format = currency_format

#     # Top Customers Sheet
#     ws_customers = wb.create_sheet("Top Customers")
    
#     customer_headers = ['Customer', 'Type', 'Amount', 'Invoices', 'Avg Invoice', 'Last Purchase']
#     for col_num, header in enumerate(customer_headers, 1):
#         cell = ws_customers.cell(row=1, column=col_num)
#         cell.value = header
#         cell.font = header_font
#         cell.fill = header_fill
#         cell.alignment = Alignment(horizontal='center')
    
#     for row_num, customer in enumerate(customer_sales[:20], 2):
#         customer_data = [
#             customer['customerid__customer_name'] or 'N/A',
#             customer['customerid__customer_type'] or 'N/A',
#             customer['total_amount'] or 0,
#             customer['invoice_count'],
#             customer['avg_invoice_value'] or 0,
#             customer['last_purchase_date'].strftime('%d-%m-%Y') if customer['last_purchase_date'] else 'N/A'
#         ]
        
#         for col_num, cell_value in enumerate(customer_data, 1):
#             cell = ws_customers.cell(row=row_num, column=col_num)
#             cell.value = cell_value
#             cell.font = normal_font
#             if col_num in [3, 5]:  # Currency columns
#                 cell.number_format = currency_format

#     # Auto-adjust column widths for all sheets
#     for ws in wb.worksheets:
#         for column in ws.columns:
#             max_length = 0
#             column_letter = get_column_letter(column[0].column)
#             for cell in column:
#                 try:
#                     if len(str(cell.value)) > max_length:
#                         max_length = len(str(cell.value))
#                 except:
#                     pass
#             adjusted_width = min((max_length + 2), 50)
#             ws.column_dimensions[column_letter].width = adjusted_width

#     # Create response
#     response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
#     response['Content-Disposition'] = f'attachment; filename="sales_analytics_{datetime.now().strftime("%Y%m%d_%H%M")}.xlsx"'
    
#     wb.save(response)
#     return response

@login_required
def export_sales_excel(request):
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    # Get data from database
    sales_data = Sales.objects.all()
    if start_date and end_date:
        sales_data = sales_data.filter(sale_date__range=[start_date, end_date])
    
    # Convert to DataFrame
    df = pd.DataFrame(list(sales_data.values()))
    
    # Create Excel response
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='Sales Report', index=False)
    
    output.seek(0)
    response = HttpResponse(output.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename="sales_report.xlsx"'
    return response

@login_required
def export_purchases_pdf(request):
    from django.http import HttpResponse
    from reportlab.pdfgen import canvas
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import inch
    from reportlab.lib import colors
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from datetime import datetime, date
    from .purchase_analytics import PurchaseAnalytics
    import io
    
    # Get date range
    start_date_str = request.GET.get('start_date', '')
    end_date_str = request.GET.get('end_date', '')
    
    # Parse dates - default to current month if no dates provided
    today = date.today()
    try:
        if start_date_str:
            if len(start_date_str) == 4:  # DDMM format
                day = int(start_date_str[:2])
                month = int(start_date_str[2:4])
                year = today.year
                start_date = date(year, month, day)
            else:
                start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        else:
            start_date = today.replace(day=1)
            
        if end_date_str:
            if len(end_date_str) == 4:  # DDMM format
                day = int(end_date_str[:2])
                month = int(end_date_str[2:4])
                year = today.year
                end_date = date(year, month, day)
            else:
                end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
        else:
            end_date = today
    except (ValueError, TypeError):
        start_date = today.replace(day=1)
        end_date = today

    # Use PurchaseAnalytics for accurate calculations
    analytics = PurchaseAnalytics(start_date, end_date)
    report_data = analytics.get_comprehensive_report()
    
    # Extract data from analytics
    core_metrics = report_data['core_metrics']
    invoice_analysis = report_data['invoice_analysis']
    realtime_stats = report_data['realtime_stats']
    
    total_purchases = core_metrics['total_purchases']
    total_paid = core_metrics['total_paid']
    total_pending = core_metrics['total_pending']
    total_invoices = core_metrics['total_invoices']
    payment_rate = core_metrics['payment_rate']
    
    paid_invoices = invoice_analysis['paid_invoices']
    partial_paid = invoice_analysis['partial_paid']
    unpaid_invoices = invoice_analysis['unpaid_invoices']
    
    unique_suppliers = realtime_stats['unique_suppliers']
    total_products_purchased = realtime_stats['total_products_purchased']
    
    # Get purchase invoices and top data
    purchase_invoices = report_data['invoices'][:20]  # Limit for PDF
    product_purchases = report_data['product_analytics'][:10]
    supplier_purchases = report_data['supplier_analytics'][:10]

    # Create PDF buffer
    buffer = io.BytesIO()
    
    # Register custom fonts with pdfmetrics
    try:
        pdfmetrics.registerFont(TTFont('Arial', 'arial.ttf'))
        pdfmetrics.registerFont(TTFont('Arial-Bold', 'arialbd.ttf'))
        title_font = 'Arial-Bold'
        body_font = 'Arial'
    except:
        title_font = 'Helvetica-Bold'
        body_font = 'Helvetica'
    
    # Create document with custom styling
    doc = SimpleDocTemplate(
        buffer, 
        pagesize=A4,
        rightMargin=0.5*inch,
        leftMargin=0.5*inch,
        topMargin=0.7*inch,
        bottomMargin=0.5*inch
    )
    
    # Create custom styles
    styles = getSampleStyleSheet()
    
    # Enhanced title style
    title_style = ParagraphStyle(
        'CustomTitle',
        parent=styles['Heading1'],
        fontSize=20,
        spaceAfter=30,
        alignment=1,  # Center
        textColor=colors.HexColor('#059669'),
        fontName=title_font
    )
    
    # Enhanced subtitle style
    subtitle_style = ParagraphStyle(
        'CustomSubtitle',
        parent=styles['Normal'],
        fontSize=12,
        spaceAfter=20,
        alignment=1,  # Center
        textColor=colors.HexColor('#64748b'),
        fontName=body_font
    )
    
    # Section header style
    section_style = ParagraphStyle(
        'SectionHeader',
        parent=styles['Heading2'],
        fontSize=14,
        spaceAfter=12,
        spaceBefore=20,
        textColor=colors.HexColor('#374151'),
        fontName=title_font
    )
    
    # Build PDF content
    story = []
    
    # Title and header
    story.append(Paragraph("🛒 Enhanced Purchase Analytics Report", title_style))
    story.append(Paragraph(
        f"Period: {start_date.strftime('%d %B %Y')} to {end_date.strftime('%d %B %Y')}<br/>"
        f"Generated: {datetime.now().strftime('%d %B %Y at %H:%M')}", 
        subtitle_style
    ))
    
    # Summary statistics table
    summary_data = [
        ['Metric', 'Value'],
        ['Total Purchases', f"₹{total_purchases:,.0f}"],
        ['Amount Paid', f"₹{total_paid:,.0f}"],
        ['Amount Pending', f"₹{total_pending:,.0f}"],
        ['Total Invoices', str(total_invoices)],
        ['Suppliers Engaged', str(unique_suppliers)],
        ['Products Purchased', f"{total_products_purchased:,.0f}"],
        ['Payment Rate', f"{payment_rate:.1f}%"]
    ]
    
    summary_table = Table(summary_data, colWidths=[3*inch, 2*inch])
    summary_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#f0fdf4')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.HexColor('#166534')),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('FONTNAME', (0, 0), (-1, 0), title_font),
        ('FONTSIZE', (0, 0), (-1, 0), 12),
        ('FONTNAME', (0, 1), (-1, -1), body_font),
        ('FONTSIZE', (0, 1), (-1, -1), 10),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
        ('GRID', (0, 0), (-1, -1), 1, colors.HexColor('#e2e8f0')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8fafc')])
    ]))
    
    story.append(summary_table)
    story.append(Spacer(1, 20))
    
    # Invoice status breakdown
    status_data = [
        ['Invoice Status', 'Count'],
        ['Paid Invoices', str(paid_invoices)],
        ['Partial Paid', str(partial_paid)],
        ['Unpaid Invoices', str(unpaid_invoices)]
    ]
    
    status_table = Table(status_data, colWidths=[3*inch, 2*inch])
    status_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#fef3c7')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.HexColor('#92400e')),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('FONTNAME', (0, 0), (-1, 0), title_font),
        ('FONTSIZE', (0, 0), (-1, 0), 12),
        ('FONTNAME', (0, 1), (-1, -1), body_font),
        ('FONTSIZE', (0, 1), (-1, -1), 10),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
        ('GRID', (0, 0), (-1, -1), 1, colors.HexColor('#e2e8f0'))
    ]))
    
    story.append(status_table)
    story.append(Spacer(1, 20))
    
    # Purchase invoices section
    if purchase_invoices:
        story.append(Paragraph(f"Purchase Invoices (Top {len(purchase_invoices)})", section_style))
        
        invoice_data = [['Invoice No', 'Date', 'Supplier', 'Total', 'Paid', 'Balance', 'Status']]
        
        for invoice in purchase_invoices:
            invoice_total = invoice['invoice_total']
            balance = invoice_total - invoice['invoice_paid']
            
            if invoice['invoice_paid'] >= invoice_total:
                status = 'Paid'
            elif invoice['invoice_paid'] > 0:
                status = 'Partial'
            else:
                status = 'Unpaid'
            
            invoice_data.append([
                str(invoice['invoice_no']),
                invoice['invoice_date'].strftime('%d-%m-%Y'),
                (invoice['supplier_name'] or 'N/A')[:15],
                f"₹{invoice_total:,.0f}",
                f"₹{invoice['invoice_paid']:,.0f}",
                f"₹{balance:,.0f}",
                status
            ])
        
        invoice_table = Table(invoice_data, repeatRows=1)
        invoice_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#059669')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('FONTNAME', (0, 0), (-1, 0), title_font),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('FONTNAME', (0, 1), (-1, -1), body_font),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#e2e8f0')),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f0fdf4')])
        ]))
        
        story.append(invoice_table)
        story.append(Spacer(1, 20))
    
    # Top products section
    if product_purchases:
        story.append(Paragraph("Top Products by Purchase Value", section_style))
        
        product_data = [['Product', 'Company', 'Quantity', 'Amount', 'Avg Rate']]
        
        for product in product_purchases:
            product_data.append([
                (product['productid__product_name'] or 'N/A')[:20],
                (product['productid__product_company'] or 'N/A')[:15],
                f"{product['total_quantity']:,.0f}",
                f"₹{product['total_amount']:,.0f}",
                f"₹{(product['avg_rate'] or 0):,.0f}"
            ])
        
        product_table = Table(product_data, repeatRows=1)
        product_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#7c3aed')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('FONTNAME', (0, 0), (-1, 0), title_font),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('FONTNAME', (0, 1), (-1, -1), body_font),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#e2e8f0')),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#faf5ff')])
        ]))
        
        story.append(product_table)
        story.append(Spacer(1, 15))
    
    # Top suppliers section
    if supplier_purchases:
        story.append(Paragraph("Top Suppliers by Purchase Value", section_style))
        
        supplier_data = [['Supplier', 'Type', 'Amount', 'Invoices', 'Payment Rate']]
        
        for supplier in supplier_purchases:
            supplier_data.append([
                (supplier['supplierid__supplier_name'] or 'N/A')[:20],
                (supplier['supplierid__supplier_type'] or 'N/A')[:10],
                f"₹{supplier['total_amount']:,.0f}",
                str(supplier['invoice_count']),
                f"{(supplier['payment_rate'] or 0):,.1f}%"
            ])
        
        supplier_table = Table(supplier_data, repeatRows=1)
        supplier_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#dc2626')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('FONTNAME', (0, 0), (-1, 0), title_font),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('FONTNAME', (0, 1), (-1, -1), body_font),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#e2e8f0')),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#fef2f2')])
        ]))
        
        story.append(supplier_table)
    
    # Build PDF
    doc.build(story)
    
    # Return PDF response
    buffer.seek(0)
    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="enhanced_purchase_analytics.pdf"'
    return response

@login_required
def export_purchases_excel(request):
    from django.http import HttpResponse
    from datetime import datetime, date
    from .purchase_analytics import PurchaseAnalytics
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill
    from openpyxl.utils import get_column_letter

    # Get date range
    start_date_str = request.GET.get('start_date', '')
    end_date_str = request.GET.get('end_date', '')
    
    # Parse dates
    today = date.today()
    try:
        if start_date_str:
            if len(start_date_str) == 4:  # DDMM format
                day = int(start_date_str[:2])
                month = int(start_date_str[2:4])
                year = today.year
                start_date = date(year, month, day)
            else:
                start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        else:
            start_date = today.replace(day=1)
            
        if end_date_str:
            if len(end_date_str) == 4:  # DDMM format
                day = int(end_date_str[:2])
                month = int(end_date_str[2:4])
                year = today.year
                end_date = date(year, month, day)
            else:
                end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
        else:
            end_date = today
    except (ValueError, TypeError):
        today = date.today()
        start_date = today.replace(day=1)
        end_date = today

    # Get comprehensive analytics
    analytics = PurchaseAnalytics(start_date, end_date)
    report_data = analytics.get_comprehensive_report()
    
    # Extract data
    core_metrics = report_data['core_metrics']
    purchase_invoices = report_data['invoices']
    product_purchases = report_data['product_analytics']
    supplier_purchases = report_data['supplier_analytics']
    realtime_stats = report_data['realtime_stats']

    # Create Excel workbook
    wb = Workbook()
    
    # Remove default sheet
    wb.remove(wb.active)
    
    # Define styles
    header_font = Font(name='Arial', size=12, bold=True, color='FFFFFF')
    normal_font = Font(name='Arial', size=10)
    title_font = Font(name='Arial', size=14, bold=True)
    header_fill = PatternFill(start_color="059669", end_color="059669", fill_type="solid")
    currency_format = '"₹"#,##0.00'
    
    # Summary Sheet
    ws_summary = wb.create_sheet("Summary")
    
    # Title
    ws_summary.merge_cells('A1:H1')
    ws_summary['A1'] = "Enhanced Purchase Analytics Report"
    ws_summary['A1'].font = title_font
    ws_summary['A1'].alignment = Alignment(horizontal='center')
    
    ws_summary['A2'] = f"Period: {start_date.strftime('%d %B %Y')} to {end_date.strftime('%d %B %Y')}"
    ws_summary['A3'] = f"Generated: {datetime.now().strftime('%d %B %Y at %H:%M')}"
    
    # KPI Section
    ws_summary['A5'] = "KEY PERFORMANCE INDICATORS"
    ws_summary['A5'].font = Font(name='Arial', size=12, bold=True)
    
    kpi_data = [
        ['Metric', 'Value'],
        ['Total Purchases', core_metrics['total_purchases']],
        ['Amount Paid', core_metrics['total_paid']],
        ['Amount Pending', core_metrics['total_pending']],
        ['Total Invoices', core_metrics['total_invoices']],
        ['Payment Rate', f"{core_metrics['payment_rate']:.1f}%"],
        ['Unique Suppliers', realtime_stats['unique_suppliers']],
        ['Products Purchased', realtime_stats['total_products_purchased']],
    ]
    
    for row_num, row_data in enumerate(kpi_data, 6):
        for col_num, cell_value in enumerate(row_data, 1):
            cell = ws_summary.cell(row=row_num, column=col_num)
            cell.value = cell_value
            if row_num == 6:  # Header row
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = Alignment(horizontal='center')
            else:
                cell.font = normal_font
            if col_num == 2 and row_num > 6 and row_num < 10:  # Currency values (rows 7-9)
                if row_num in [7, 8, 9]:  # Purchases, Paid, Pending
                    cell.number_format = currency_format

    # Purchase Invoices Sheet
    ws_invoices = wb.create_sheet("Purchase Invoices")
    
    invoice_headers = ['Invoice No', 'Date', 'Supplier', 'Type', 'Total Amount', 'Paid Amount', 'Balance', 'Status']
    for col_num, header in enumerate(invoice_headers, 1):
        cell = ws_invoices.cell(row=1, column=col_num)
        cell.value = header
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')
    
    for row_num, invoice in enumerate(purchase_invoices, 2):
        invoice_total = invoice['invoice_total']
        balance = invoice_total - invoice['invoice_paid']
        status = "Paid" if invoice['invoice_paid'] >= invoice_total else "Partial" if invoice['invoice_paid'] > 0 else "Unpaid"
        
        invoice_data = [
            invoice['invoice_no'],
            invoice['invoice_date'],
            invoice['supplier_name'],
            invoice['supplier_type'],
            invoice_total,
            invoice['invoice_paid'],
            balance,
            status
        ]
        
        for col_num, cell_value in enumerate(invoice_data, 1):
            cell = ws_invoices.cell(row=row_num, column=col_num)
            cell.value = cell_value
            cell.font = normal_font
            if col_num in [5, 6, 7]:  # Currency columns
                cell.number_format = currency_format

    # Top Products Sheet
    ws_products = wb.create_sheet("Top Products")
    
    product_headers = ['Product', 'Company', 'Category', 'Quantity', 'Amount', 'Avg Rate', 'Invoices']
    for col_num, header in enumerate(product_headers, 1):
        cell = ws_products.cell(row=1, column=col_num)
        cell.value = header
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')
    
    for row_num, product in enumerate(product_purchases[:20], 2):
        product_data = [
            product['productid__product_name'] or 'N/A',
            product['productid__product_company'] or 'N/A',
            product['productid__product_category'] or 'N/A',
            product['total_quantity'],
            product['total_amount'],
            product['avg_rate'] or 0,
            product['invoice_count']
        ]
        
        for col_num, cell_value in enumerate(product_data, 1):
            cell = ws_products.cell(row=row_num, column=col_num)
            cell.value = cell_value
            cell.font = normal_font
            if col_num in [5, 6]:  # Currency columns
                cell.number_format = currency_format

    # Top Suppliers Sheet
    ws_suppliers = wb.create_sheet("Top Suppliers")
    
    supplier_headers = ['Supplier', 'Type', 'Amount', 'Invoices', 'Payment Rate', 'Last Purchase']
    for col_num, header in enumerate(supplier_headers, 1):
        cell = ws_suppliers.cell(row=1, column=col_num)
        cell.value = header
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')
    
    for row_num, supplier in enumerate(supplier_purchases[:20], 2):
        supplier_data = [
            supplier['supplierid__supplier_name'] or 'N/A',
            supplier['supplierid__supplier_type'] or 'N/A',
            supplier['total_amount'] or 0,
            supplier['invoice_count'],
            f"{supplier['payment_rate']:.1f}%" if supplier['payment_rate'] else '0.0%',
            supplier['last_purchase_date'].strftime('%d-%m-%Y') if supplier['last_purchase_date'] else 'N/A'
        ]
        
        for col_num, cell_value in enumerate(supplier_data, 1):
            cell = ws_suppliers.cell(row=row_num, column=col_num)
            cell.value = cell_value
            cell.font = normal_font
            if col_num == 3:  # Currency column
                cell.number_format = currency_format

    # Auto-adjust column widths for all sheets
    for ws in wb.worksheets:
        for column in ws.columns:
            max_length = 0
            column_letter = get_column_letter(column[0].column)
            for cell in column:
                try:
                    if len(str(cell.value)) > max_length:
                        max_length = len(str(cell.value))
                except:
                    pass
            adjusted_width = min((max_length + 2), 50)
            ws.column_dimensions[column_letter].width = adjusted_width

    # Create response
    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="purchase_analytics_{datetime.now().strftime("%Y%m%d_%H%M")}.xlsx"'
    
    wb.save(response)
    return response

@login_required
def export_financial_pdf(request):
    from django.http import HttpResponse
    
    response = HttpResponse(content_type='text/html')
    response['Content-Disposition'] = 'inline; filename="financial_report.html"'
    
    # Get basic financial data
    total_receivables = 0
    for invoice in SalesInvoiceMaster.objects.all():
        balance = invoice.balance_due
        if balance > 0:
            total_receivables += balance
    
    total_payables = _supplier_outstanding_total()
    
    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>Financial Report</title>
        <style>
            body {{ font-family: Arial, sans-serif; margin: 20px; }}
            table {{ width: 100%; border-collapse: collapse; margin-top: 20px; }}
            th, td {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
            th {{ background-color: #f2f2f2; font-weight: bold; }}
            h1 {{ color: #333; text-align: center; }}
            @media print {{ body {{ margin: 0; }} }}
        </style>
    </head>
    <body>
        <h1>Financial Report</h1>
        <table>
            <thead>
                <tr>
                    <th>Metric</th>
                    <th>Amount</th>
                </tr>
            </thead>
            <tbody>
                <tr>
                    <td>Total Receivables</td>
                    <td>&#8377;{total_receivables:.2f}</td>
                </tr>
                <tr>
                    <td>Total Payables</td>
                    <td>&#8377;{total_payables:.2f}</td>
                </tr>
                <tr>
                    <td>Net Position</td>
                    <td>&#8377;{total_receivables - total_payables:.2f}</td>
                </tr>
            </tbody>
        </table>
        <script>window.print();</script>
    </body>
    </html>
    """
    
    response.write(html_content)
    return response

@login_required
def export_financial_excel(request):
    import csv
    from django.http import HttpResponse
    
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="financial_report.csv"'
    
    writer = csv.writer(response)
    writer.writerow(['Metric', 'Amount'])
    
    # Get basic financial data
    total_receivables = 0
    for invoice in SalesInvoiceMaster.objects.all():
        balance = invoice.balance_due
        if balance > 0:
            total_receivables += balance
    
    total_payables = _supplier_outstanding_total()
    
    writer.writerow(['Total Receivables', total_receivables])
    writer.writerow(['Total Payables', total_payables])
    writer.writerow(['Net Position', total_receivables - total_payables])
    
    return response

# Finance views
@login_required
def payment_list(request):
    context = {
        'payments': payments,
        'title': 'Payments'
    }
    return render(request, 'finance/payment_list.html', context)

@login_required
def add_payment(request):
    if request.method == 'POST':
        payment = PaymentMaster.objects.create(
            payment_date=request.POST.get('payment_date'),
            payment_amount=request.POST.get('payment_amount'),
            payment_method=request.POST.get('payment_method'),
            payment_description=request.POST.get('payment_description'),
            payment_reference=request.POST.get('payment_reference')
        )
        messages.success(request, 'Payment added successfully!')
        return redirect('payment_list')
    
    context = {'title': 'Add Payment'}
    return render(request, 'finance/payment_form.html', context)

@login_required
def receipt_list(request):
    receipts = SalesInvoicePaid.objects.all().order_by('-receipt_date')
    context = {
        'receipts': receipts,
        'title': 'Receipts'
    }
    return render(request, 'finance/receipt_list.html', context)

@login_required
def add_receipt(request):
    if request.method == 'POST':
        # Create a sales invoice payment record instead
        receipt = SalesInvoicePaid.objects.create(
            sales_ip_invoice_no_id=request.POST.get('invoice_id'),
            sales_payment_amount=request.POST.get('receipt_amount'),
            sales_payment_mode=request.POST.get('receipt_method'),
            sales_payment_ref_no=request.POST.get('receipt_reference'),
            sales_payment_date=request.POST.get('receipt_date')
        )
        messages.success(request, 'Receipt added successfully!')
        return redirect('sales_invoice_list')
    
    # Get all sales invoices for dropdown
    invoices = SalesInvoiceMaster.objects.all().order_by('-sales_invoice_date')
    
    context = {
        'title': 'Add Receipt',
        'invoices': invoices
    }
    return render(request, 'finance/receipt_form.html', context)

@login_required
@login_required
def sale_rate_list(request):
    from django.core.paginator import Paginator
    from django.db.models import Q
    
    # Get search query
    search_query = request.GET.get('search', '')
    
    # Get all sale rates directly from SaleRateMaster
    sale_rates = SaleRateMaster.objects.select_related('productid').all()
    
    # Apply search filter
    if search_query:
        sale_rates = sale_rates.filter(
            Q(productid__product_name__icontains=search_query) |
            Q(productid__product_company__icontains=search_query) |
            Q(product_batch_no__icontains=search_query)
        )
    
    # Order by product name and batch
    sale_rates = sale_rates.order_by('productid__product_name', 'product_batch_no')
    
    # Pagination
    paginator = Paginator(sale_rates, 50)
    page_number = request.GET.get('page')
    sale_rates_page = paginator.get_page(page_number)
    
    context = {
        'sale_rates': sale_rates_page,
        'search_query': search_query,
        'title': 'Batch Rates'
    }
    return render(request, 'rates/sale_rate_list.html', context)

@login_required
def add_sale_rate(request):
    if request.method == 'POST':
        form = SaleRateForm(request.POST)
        if form.is_valid():
            try:
                # Check if rate already exists for this product and batch
                existing_rate = SaleRateMaster.objects.filter(
                    productid=form.cleaned_data['productid'],
                    product_batch_no=form.cleaned_data['product_batch_no']
                ).first()
                
                if existing_rate:
                    # Update existing rate
                    existing_rate.rate_A = form.cleaned_data['rate_A']
                    existing_rate.rate_B = form.cleaned_data['rate_B']
                    existing_rate.rate_C = form.cleaned_data['rate_C']
                    existing_rate.save()
                    messages.success(request, 'Sale rate updated successfully!')
                else:
                    # Create new rate
                    form.save()
                    messages.success(request, 'Sale rate added successfully!')
                
                return redirect('sale_rate_list')
            except Exception as e:
                messages.error(request, f'Error saving sale rate: {str(e)}')
        else:
            # Form validation errors
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f'{field}: {error}')
    else:
        form = SaleRateForm()
    
    context = {
        'form': form,
        'title': 'Add Sale Rate'
    }
    return render(request, 'rates/sale_rate_form.html', context)

@login_required
def update_sale_rate(request, pk):
    rate = get_object_or_404(SaleRateMaster, id=pk)
    
    if request.method == 'POST':
        form = SaleRateForm(request.POST, instance=rate)
        if form.is_valid():
            form.save()
            messages.success(request, 'Sale rate updated successfully!')
            return redirect('sale_rate_list')
    else:
        form = SaleRateForm(instance=rate)
    
    context = {
        'form': form,
        'rate': rate,
        'title': 'Update Sale Rate'
    }
    return render(request, 'rates/sale_rate_form.html', context)

@login_required
def delete_sale_rate(request, pk):
    rate = get_object_or_404(SaleRateMaster, id=pk)
    
    if request.method == 'POST':
        rate.delete()
        messages.success(request, 'Sale rate deleted successfully!')
        return redirect('sale_rate_list')
    
    context = {
        'rate': rate,
        'title': 'Delete Sale Rate'
    }
    return render(request, 'rates/sale_rate_confirm_delete.html', context)

@login_required
def get_sales_analytics_api(request):
    """API endpoint for sales analytics data"""
    from datetime import datetime
    from .sales_analytics import get_sales_analytics
    
    try:
        start_date_str = request.GET.get('start_date')
        end_date_str = request.GET.get('end_date')
        
        start_date = None
        end_date = None
        
        if start_date_str:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        if end_date_str:
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
        
        analytics_data = get_sales_analytics(start_date, end_date)
        
        return JsonResponse({
            'success': True,
            'data': analytics_data
        })
        
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)

@login_required
def get_product_batches(request):
    product_id = request.GET.get('product_id')
    
    if not product_id:
        return JsonResponse({'error': 'Product ID is required'}, status=400)
    
    try:
        # Get all unique batches for this product from purchase records
        batches = PurchaseMaster.objects.filter(
            productid=product_id
        ).values(
            'product_batch_no',
            'product_expiry',
            'product_MRP'
        ).distinct()
        
        batch_list = []
        for batch in batches:
            # Get stock for this batch
            batch_quantity, batch_free_qty, is_available = get_batch_stock_status(
                product_id, batch['product_batch_no']
            )
            
            batch_list.append({
                'batch_no': batch['product_batch_no'],
                'expiry': batch['product_expiry'],
                'stock': batch_quantity,
                'mrp': float(batch['product_MRP'] or 0),
                'is_available': is_available
            })
        
        return JsonResponse({
            'success': True,
            'batches': batch_list
        })
        
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)

@login_required
def get_batch_details(request):
    product_id = request.GET.get('product_id')
    batch_no = request.GET.get('batch_no')
    
    if not product_id or not batch_no:
        return JsonResponse({'error': 'Missing parameters'}, status=400)
    
    try:
        # Get batch details from purchase records
        purchase = PurchaseMaster.objects.filter(
            productid=product_id,
            product_batch_no=batch_no
        ).first()
        
        if purchase:
            # Get available stock
            batch_quantity, batch_free_qty, is_available = get_batch_stock_status(product_id, batch_no)
            
            # Get sale rates if available
            try:
                sale_rate = SaleRateMaster.objects.get(
                    productid=product_id,
                    product_batch_no=batch_no
                )
                rates = {
                    'rate_A': float(sale_rate.rate_A or 0),
                    'rate_B': float(sale_rate.rate_B or 0),
                    'rate_C': float(sale_rate.rate_C or 0)
                }
            except SaleRateMaster.DoesNotExist:
                rates = {'rate_A': 0, 'rate_B': 0, 'rate_C': 0}
            
            # Handle expiry date formatting
            expiry_str = ''
            if purchase.product_expiry:
                try:
                    if hasattr(purchase.product_expiry, 'strftime'):
                        expiry_str = purchase.product_expiry.strftime('%m-%Y')
                    else:
                        expiry_str = str(purchase.product_expiry)
                except:
                    expiry_str = str(purchase.product_expiry)
            
            return JsonResponse({
                'mrp': float(purchase.product_MRP or 0),
                'expiry': expiry_str,
                'available_stock': batch_quantity,
                'is_available': is_available,
                'rates': rates
            })
        else:
            return JsonResponse({'error': 'Batch not found'}, status=404)
            
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)

@login_required
def get_product_batch_selector(request):
    """API endpoint for Alt+W batch selection dialog - fetches from both Purchase and Challan"""
    product_id = request.GET.get('product_id')
    sales_invoice_date = request.GET.get('sales_invoice_date') or request.GET.get('invoice_date')
    # Both sales/return forms use this endpoint; accept their shared date parameter.
    
    if not product_id:
        return JsonResponse({'error': 'Product ID is required'}, status=400)
    
    try:
        from .models import SupplierChallanMaster
        product = ProductMaster.objects.get(productid=product_id)
        batch_dict = {}

        # Parse sales invoice date for filtering
        filter_date = None
        if sales_invoice_date:
            try:
                filter_date = datetime.strptime(sales_invoice_date, '%Y-%m-%d').date()
            except ValueError:
                return JsonResponse({'error': 'Invalid invoice date'}, status=400)
        
        # 1. Get batches from PurchaseMaster (only where invoice_date <= sales_invoice_date)
        purchase_qs = PurchaseMaster.objects.filter(productid=product_id)
        if filter_date:
            purchase_qs = purchase_qs.filter(product_invoiceid__invoice_date__lte=filter_date)
        purchase_batches = purchase_qs.values(
            'product_batch_no',
            'product_expiry',
            'product_MRP',
            'product_actual_rate',
            'product_free_qty',
            'product_packing',
        ).distinct()
        
        for batch in purchase_batches:
            batch_no = batch['product_batch_no']
            batch_quantity, batch_free_qty, is_available = get_batch_stock_status(product_id, batch_no)
            
            try:
                sale_rate = SaleRateMaster.objects.get(productid=product_id, product_batch_no=batch_no)
                rates = {'rate_A': float(sale_rate.rate_A or 0), 'rate_B': float(sale_rate.rate_B or 0), 'rate_C': float(sale_rate.rate_C or 0)}
            except SaleRateMaster.DoesNotExist:
                rates = {'rate_A': 0, 'rate_B': 0, 'rate_C': 0}
            
            expiry_display = str(batch['product_expiry']) if batch['product_expiry'] else 'N/A'
            
            batch_dict[batch_no] = {
                'batch_no': batch_no,
                'expiry': expiry_display,
                'mrp': float(batch['product_MRP'] or 0),
                'purchase_rate': float(batch['product_actual_rate'] or 0),
                'packing': batch.get('product_packing') or product.product_packing or '',
                'stock': batch_quantity,
                'free_qty': batch_free_qty,
                'is_available': is_available,
                'rates': rates
            }
        
        # 2. Get batches from SupplierChallanMaster (only where challan_date <= sales_invoice_date)
        challan_qs = SupplierChallanMaster.objects.filter(product_id=product_id)
        if filter_date:
            challan_qs = challan_qs.filter(product_challan_id__challan_date__lte=filter_date)
        challan_batches = challan_qs.values(
            'product_batch_no',
            'product_expiry',
            'product_mrp',
            'product_purchase_rate',
            'product_packing',
        ).distinct()
        
        for batch in challan_batches:
            batch_no = batch['product_batch_no']
            if batch_no in batch_dict:
                continue
            
            batch_quantity, batch_free_qty, is_available = get_batch_stock_status(product_id, batch_no)
            
            try:
                sale_rate = SaleRateMaster.objects.get(productid=product_id, product_batch_no=batch_no)
                rates = {'rate_A': float(sale_rate.rate_A or 0), 'rate_B': float(sale_rate.rate_B or 0), 'rate_C': float(sale_rate.rate_C or 0)}
            except SaleRateMaster.DoesNotExist:
                rates = {'rate_A': 0, 'rate_B': 0, 'rate_C': 0}
            
            expiry_display = str(batch['product_expiry']) if batch['product_expiry'] else 'N/A'
            
            batch_dict[batch_no] = {
                'batch_no': batch_no,
                'expiry': expiry_display,
                'mrp': float(batch['product_mrp'] or 0),
                'purchase_rate': float(batch['product_purchase_rate'] or 0),
                'packing': batch.get('product_packing') or product.product_packing or '',
                'stock': batch_quantity,
                'free_qty': batch_free_qty,
                'is_available': is_available,
                'rates': rates
            }
        
        return JsonResponse({'success': True, 'batches': list(batch_dict.values())})
        
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)

@login_required
def search_products_api(request):
    """API endpoint for product search functionality"""
    search_term = request.GET.get('search', '').strip()
    
    if not search_term or len(search_term) < 2:
        return JsonResponse({'success': False, 'error': 'Search term too short'}, status=400)
    
    try:
        # Search products by name or company
        products = ProductMaster.objects.filter(
            Q(product_name__icontains=search_term) |
            Q(product_company__icontains=search_term)
        ).order_by('product_name')[:20]  # Limit to 20 results
        
        product_list = []
        for product in products:
            product_list.append({
                'id': product.productid,
                'name': product.product_name,
                'company': product.product_company,
                'category': product.product_category or 'N/A'
            })
        
        return JsonResponse({
            'success': True,
            'products': product_list
        })
        
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)

@login_required
def get_customer_rate_info(request):
    """API endpoint to get customer rate information"""
    customer_id = request.GET.get('customer_id')
    
    if not customer_id:
        return JsonResponse({'success': False, 'error': 'Customer ID required'}, status=400)
    
    try:
        customer = CustomerMaster.objects.get(customerid=customer_id)
        
        # Map customer type to rate type
        rate_mapping = {
            'A': 'Rate A',
            'B': 'Rate B', 
            'C': 'Rate C',
            'Type-A': 'Rate A',
            'Type-B': 'Rate B',
            'Type-C': 'Rate C'
        }
        
        customer_type = customer.customer_type or 'A'
        rate_type = rate_mapping.get(customer_type, 'Rate A')
        
        return JsonResponse({
            'success': True,
            'customer_type': customer_type,
            'rate_type': rate_type
        })
        
    except CustomerMaster.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Customer not found'}, status=404)
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)

# Missing finance view functions
@login_required
def edit_payment(request, pk):
    payment = get_object_or_404(payment_id=pk)
    
    if request.method == 'POST':
        payment.payment_date = request.POST.get('payment_date')
        payment.payment_amount = request.POST.get('payment_amount')
        payment.payment_method = request.POST.get('payment_method')
        payment.payment_description = request.POST.get('payment_description')
        payment.payment_reference = request.POST.get('payment_reference')
        payment.save()
        messages.success(request, 'Payment updated successfully!')
        return redirect('payment_list')
    
    context = {
        'payment': payment,
        'title': 'Edit Payment'
    }
    return render(request, 'finance/payment_form.html', context)

@login_required
def delete_payment(request, pk):
    payment = get_object_or_404(payment_id=pk)
    
    if request.method == 'POST':
        payment.delete()
        messages.success(request, 'Payment deleted successfully!')
        return redirect('payment_list')
    
    context = {
        'payment': payment,
        'title': 'Delete Payment'
    }
    return render(request, 'finance/payment_confirm_delete.html', context)

@login_required
def edit_receipt(request, pk):
    receipt = get_object_or_404(receipt_id=pk)
    
    if request.method == 'POST':
        receipt.receipt_date = request.POST.get('receipt_date')
        receipt.receipt_amount = request.POST.get('receipt_amount')
        receipt.receipt_method = request.POST.get('receipt_method')
        receipt.receipt_description = request.POST.get('receipt_description')
        receipt.receipt_reference = request.POST.get('receipt_reference')
        receipt.save()
        messages.success(request, 'Receipt updated successfully!')
        return redirect('receipt_list')
    
    context = {
        'receipt': receipt,
        'title': 'Edit Receipt'
    }
    return render(request, 'finance/receipt_form.html', context)

@login_required
def delete_receipt(request, pk):
    receipt = get_object_or_404(receipt_id=pk)
    
    if request.method == 'POST':
        receipt.delete()
        messages.success(request, 'Receipt deleted successfully!')
        return redirect('receipt_list')
    
    context = {
        'receipt': receipt,
        'title': 'Delete Receipt'
    }
    return render(request, 'finance/receipt_confirm_delete.html', context)

@login_required
def get_sales_analytics_api(request):
    """API endpoint for real-time sales analytics data"""
    from datetime import datetime
    from .sales_analytics import get_sales_analytics
    
    # Get date range
    start_date_str = request.GET.get('start_date')
    end_date_str = request.GET.get('end_date')
    
    try:
        start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date() if start_date_str else None
        end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date() if end_date_str else None
    except ValueError:
        start_date = end_date = None
    
    # Get comprehensive analytics
    analytics_data = get_sales_analytics(start_date, end_date)
    
    return JsonResponse({
        'success': True,
        'data': analytics_data
    })



# Export functions for finance
@login_required
def export_payments_pdf(request):
    return JsonResponse({'status': 'ok'})

@login_required
def export_payments_excel(request):
    return JsonResponse({'status': 'ok'})

@login_required
def export_payments_print(request):
    return JsonResponse({'status': 'ok'})

@login_required
def export_receipts_pdf(request):
    return JsonResponse({'status': 'ok'})

@login_required
def export_receipts_excel(request):
    return JsonResponse({'status': 'ok'})

@login_required
def export_receipts_print(request):
    return JsonResponse({'status': 'ok'})

@login_required
def get_customer_rate_info(request):
    customer_id = request.GET.get('customer_id')
    
    if not customer_id:
        return JsonResponse({'error': 'Customer ID is required'}, status=400)
    
    try:
        customer = CustomerMaster.objects.get(customerid=customer_id)
        
        # Extract rate type from customer type
        customer_type = customer.customer_type
        if 'A' in customer_type or customer_type == 'TYPE-A':
            rate_type = 'A'
        elif 'B' in customer_type or customer_type == 'TYPE-B':
            rate_type = 'B'
        elif 'C' in customer_type or customer_type == 'TYPE-C':
            rate_type = 'C'
        else:
            rate_type = 'A'  # Default
        
        return JsonResponse({
            'success': True,
            'customer_type': customer_type,
            'rate_type': rate_type
        })
        
    except CustomerMaster.DoesNotExist:
        return JsonResponse({'error': 'Customer not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)

@login_required
def search_products_api(request):
    """API endpoint for product search"""
    query = request.GET.get('q', '').strip()
    
    if len(query) < 2:
        return JsonResponse({'products': []})
    
    try:
        products = ProductMaster.objects.filter(
            Q(product_name__icontains=query) |
            Q(product_company__icontains=query)
        ).order_by('product_name')[:10]
        
        product_list = []
        for product in products:
            product_list.append({
                'id': product.productid,
                'name': product.product_name,
                'company': product.product_company,
                'packing': product.product_packing
            })
        
        return JsonResponse({'products': product_list})
        
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)

@login_required
def get_sales_analytics_api(request):
    """API endpoint for sales analytics"""
    try:
        # Basic analytics data
        total_invoices = SalesInvoiceMaster.objects.count()
        total_sales = SalesMaster.objects.aggregate(Sum('sale_total_amount'))['sale_total_amount__sum'] or 0
        
        return JsonResponse({
            'success': True,
            'total_invoices': total_invoices,
            'total_sales': total_sales
        })
        
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)

# Sale Rate Management Views
@login_required
@login_required
def add_sale_rate(request):
    if request.method == 'POST':
        form = SaleRateForm(request.POST)
        if form.is_valid():
            sale_rate = form.save()
            messages.success(request, f"Sale rate for {sale_rate.productid.product_name} - Batch {sale_rate.product_batch_no} added successfully!")
            return redirect('sale_rate_list')
    else:
        form = SaleRateForm()
    
    context = {
        'form': form,
        'title': 'Add Sale Rate'
    }
    return render(request, 'rates/sale_rate_form.html', context)

@login_required
def update_sale_rate(request, pk):
    sale_rate = get_object_or_404(SaleRateMaster, id=pk)
    
    if request.method == 'POST':
        form = SaleRateForm(request.POST, instance=sale_rate)
        if form.is_valid():
            form.save()
            messages.success(request, f"Sale rate for {sale_rate.productid.product_name} - Batch {sale_rate.product_batch_no} updated successfully!")
            return redirect('sale_rate_list')
    else:
        form = SaleRateForm(instance=sale_rate)
    
    context = {
        'form': form,
        'sale_rate': sale_rate,
        'title': 'Update Sale Rate'
    }
    return render(request, 'rates/sale_rate_form.html', context)

@login_required
def delete_sale_rate(request, pk):
    if not request.user.user_type.lower() in ['admin']:
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('sale_rate_list')
        
    sale_rate = get_object_or_404(SaleRateMaster, id=pk)
    
    if request.method == 'POST':
        product_name = sale_rate.productid.product_name
        batch_no = sale_rate.product_batch_no
        try:
            sale_rate.delete()
            messages.success(request, f"Sale rate for {product_name} - Batch {batch_no} deleted successfully!")
        except Exception as e:
            messages.error(request, f"Cannot delete sale rate. Error: {str(e)}")
        return redirect('sale_rate_list')
    
    context = {
        'sale_rate': sale_rate,
        'title': 'Delete Sale Rate'
    }
    return render(request, 'rates/sale_rate_confirm_delete.html', context)

# Missing API endpoints
@login_required
def get_sales_analytics_api(request):
    return JsonResponse({'status': 'gtt'})


@login_required
def export_purchases_excel(request):
    """
    Export purchases data to Excel using OpenPyXL
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
    from django.http import HttpResponse
    from datetime import datetime, date
    from .models import PurchaseMaster, InvoiceMaster, SupplierMaster, ProductMaster
    import io

    def parse_date(date_str):
        """Parse date from various formats including DDMM"""
        if not date_str:
            return None
        
        if not date_str.strip():
            return None
            
        # Handle DDMM format (4 digits)
        if len(date_str) == 4 and date_str.isdigit():
            try:
                day = int(date_str[:2])
                month = int(date_str[2:4])
                year = datetime.now().year
                return date(year, month, day)
            except ValueError:
                return None
        
        # Handle DD/MM format
        if len(date_str) == 5 and '/' in date_str:
            try:
                day, month = date_str.split('/')
                year = datetime.now().year
                return date(year, int(month), int(day))
            except ValueError:
                return None
        
        # Handle YYYY-MM-DD format
        if len(date_str) == 10 and '-' in date_str:
            try:
                return datetime.strptime(date_str, '%Y-%m-%d').date()
            except ValueError:
                return None
        
        # Handle DD-MM-YYYY format
        if len(date_str) == 10 and '-' in date_str:
            try:
                return datetime.strptime(date_str, '%d-%m-%Y').date()
            except ValueError:
                return None
        
        return None

    try:
        # Get filter parameters
        start_date_str = request.GET.get('start_date', '')
        end_date_str = request.GET.get('end_date', '')
        supplier_id = request.GET.get('supplier_id', '')
        invoice_no = request.GET.get('invoice_no', '')
        
        # Parse dates with DDMM support
        today = date.today()
        start_date = parse_date(start_date_str)
        end_date = parse_date(end_date_str)
        
        # Set default dates if parsing failed or not provided
        if not start_date:
            start_date = today.replace(day=1)  # First day of current month
            
        if not end_date:
            end_date = today

        # Get purchases data
        purchases_data = PurchaseMaster.objects.filter(
            product_invoiceid__invoice_date__range=[start_date, end_date]
        ).select_related(
            'product_invoiceid',
            'product_invoiceid__supplierid',
            'productid'
        )

        # Apply filters
        if supplier_id:
            purchases_data = purchases_data.filter(product_invoiceid__supplierid=supplier_id)
            
        if invoice_no:
            purchases_data = purchases_data.filter(product_invoice_no__icontains=invoice_no)

        # Create workbook and worksheet
        wb = Workbook()
        ws = wb.active
        ws.title = "Purchase Report"

        # Define styles
        header_font = Font(name='Arial', size=12, bold=True, color='FFFFFF')
        normal_font = Font(name='Arial', size=10)
        title_font = Font(name='Arial', size=14, bold=True)
        header_fill = PatternFill(start_color="2E8B57", end_color="2E8B57", fill_type="solid")  # Green header
        currency_format = '#,##0.00'
        
        thin_border = Border(
            left=Side(style='thin'),
            right=Side(style='thin'),
            top=Side(style='thin'),
            bottom=Side(style='thin')
        )

        # Title and headers
        ws.merge_cells('A1:J1')
        ws['A1'] = "PURCHASE ORDER REPORT"
        ws['A1'].font = title_font
        ws['A1'].alignment = Alignment(horizontal='center')
        
        ws.merge_cells('A2:J2')
        ws['A2'] = f"Report Period: {start_date.strftime('%d-%m-%Y')} to {end_date.strftime('%d-%m-%Y')}"
        ws['A2'].font = Font(bold=True)
        ws['A2'].alignment = Alignment(horizontal='center')
        
        ws.merge_cells('A3:J3')
        ws['A3'] = f"Generated on: {datetime.now().strftime('%d-%m-%Y %H:%M')}"
        ws['A3'].alignment = Alignment(horizontal='center')
        
        if supplier_id:
            supplier = SupplierMaster.objects.filter(supplierid=supplier_id).first()
            if supplier:
                ws.merge_cells('A4:J4')
                ws['A4'] = f"Supplier: {supplier.supplier_name}"
                ws['A4'].alignment = Alignment(horizontal='center')

        # Column headers
        headers = [
            'S.No', 'Invoice No', 'Date', 'Supplier', 'Product', 
            'Batch No', 'Expiry', 'Qty', 'Purchase Rate', 'Total Amount'
        ]
        
        header_row = 6
        for col, header in enumerate(headers, 1):
            cell = ws.cell(row=header_row, column=col)
            cell.value = header
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal='center', vertical='center')
            cell.border = thin_border

        # Data rows
        row_num = header_row + 1
        total_amount = 0
        total_quantity = 0
        serial_number = 1
        
        for purchase in purchases_data:
            # Serial number
            ws.cell(row=row_num, column=1, value=serial_number)
            ws.cell(row=row_num, column=1).alignment = Alignment(horizontal='center')
            
            # Invoice details
            ws.cell(row=row_num, column=2, value=purchase.product_invoiceid.invoice_no)
            ws.cell(row=row_num, column=3, value=purchase.product_invoiceid.invoice_date.strftime('%d-%m-%Y'))
            
            # Supplier
            ws.cell(row=row_num, column=4, value=purchase.product_invoiceid.supplierid.supplier_name)
            
            # Product details
            ws.cell(row=row_num, column=5, value=purchase.product_name)
            ws.cell(row=row_num, column=6, value=purchase.product_batch_no)
            
            # Expiry date
            expiry_display = 'N/A'
            if purchase.product_expiry:
                if isinstance(purchase.product_expiry, str):
                    expiry_display = purchase.product_expiry
                else:
                    expiry_display = purchase.product_expiry.strftime('%m-%Y')
            ws.cell(row=row_num, column=7, value=expiry_display)
            ws.cell(row=row_num, column=7).alignment = Alignment(horizontal='center')
            
            # Numeric values
            ws.cell(row=row_num, column=8, value=float(purchase.product_quantity))
            ws.cell(row=row_num, column=8).alignment = Alignment(horizontal='center')
            
            ws.cell(row=row_num, column=9, value=float(purchase.product_actual_rate))
            ws.cell(row=row_num, column=9).number_format = currency_format
            
            ws.cell(row=row_num, column=10, value=float(purchase.total_amount))
            ws.cell(row=row_num, column=10).number_format = currency_format
            
            # Add borders to all cells
            for col in range(1, len(headers) + 1):
                ws.cell(row=row_num, column=col).border = thin_border
                if col not in [1, 7, 8]:  # Center align serial, expiry, and quantity
                    ws.cell(row=row_num, column=col).alignment = Alignment(horizontal='left', vertical='center')
            
            total_amount += float(purchase.total_amount)
            total_quantity += float(purchase.product_quantity)
            serial_number += 1
            row_num += 1

        # Summary section
        if row_num > header_row + 1:
            # Empty row
            row_num += 1
            
            # Total row for amount
            ws.merge_cells(f'A{row_num}:I{row_num}')
            total_cell = ws.cell(row=row_num, column=1, value="TOTAL PURCHASE AMOUNT:")
            total_cell.font = Font(bold=True, size=12)
            total_cell.alignment = Alignment(horizontal='right')
            
            amount_cell = ws.cell(row=row_num, column=10, value=total_amount)
            amount_cell.font = Font(bold=True, size=12)
            amount_cell.number_format = currency_format
            
            # Add border and color to total row
            for col in range(1, len(headers) + 1):
                ws.cell(row=row_num, column=col).border = thin_border
                ws.cell(row=row_num, column=col).fill = PatternFill(start_color="90EE90", end_color="90EE90", fill_type="solid")

            # Quantity summary row
            row_num += 1
            ws.merge_cells(f'A{row_num}:I{row_num}')
            qty_cell = ws.cell(row=row_num, column=1, value="TOTAL QUANTITY:")
            qty_cell.font = Font(bold=True)
            qty_cell.alignment = Alignment(horizontal='right')
            
            qty_value_cell = ws.cell(row=row_num, column=10, value=total_quantity)
            qty_value_cell.font = Font(bold=True)
            qty_value_cell.alignment = Alignment(horizontal='center')

            # Statistics row
            row_num += 1
            ws.merge_cells(f'A{row_num}:I{row_num}')
            stats_cell = ws.cell(row=row_num, column=1, value=f"Total Purchase Items: {serial_number - 1}")
            stats_cell.font = Font(bold=True)
            stats_cell.alignment = Alignment(horizontal='right')

        else:
            # No data message
            ws.merge_cells(f'A{row_num}:J{row_num}')
            ws.cell(row=row_num, column=1, value="No purchase data found for the selected period.")
            ws.cell(row=row_num, column=1).alignment = Alignment(horizontal='center')
            ws.cell(row=row_num, column=1).font = Font(italic=True, color="FF0000")

        # Auto-adjust column widths
        column_widths = {
            'A': 8,   # S.No
            'B': 15,  # Invoice No
            'C': 12,  # Date
            'D': 25,  # Supplier
            'E': 35,  # Product
            'F': 15,  # Batch No
            'G': 10,  # Expiry
            'H': 8,   # Qty
            'I': 15,  # Purchase Rate
            'J': 15   # Total Amount
        }
        
        for col, width in column_widths.items():
            ws.column_dimensions[col].width = width

        # Freeze header row
        ws.freeze_panes = ws['A7']

        # Create response
        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        filename = f"purchase_report_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        
        # Save workbook to response
        wb.save(response)
        return response

    except Exception as e:
        import traceback
        error_details = traceback.format_exc()
        print(f"Purchase Excel generation error: {str(e)}")
        print(f"Error details: {error_details}")
        
        from django.http import JsonResponse
        return JsonResponse({
            'error': f'Failed to generate Excel: {str(e)}',
            'details': 'Check the date format. Use DDMM, DD/MM, or YYYY-MM-DD format'
        }, status=500)

@login_required
def export_financial_pdf(request):
    return JsonResponse({'status': 'ok'})

@login_required
def export_financial_excel(request):
    """
    Export comprehensive financial data to Excel with all specified metrics
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
    from django.http import HttpResponse
    from datetime import datetime, date, timedelta
    from django.db.models import Sum, Count, Avg, F, Q
    from .models import (
        SalesInvoiceMaster, InvoiceMaster, SalesMaster, PurchaseMaster,
        CustomerMaster, SupplierMaster, ReturnSalesInvoiceMaster, ReturnInvoiceMaster,
        ReturnSalesMaster, ReturnPurchaseMaster
    )
    import io

    def parse_date(date_str):
        """Parse date from various formats including DDMM"""
        if not date_str:
            return None
        if not date_str.strip():
            return None
            
        # Handle DDMM format (4 digits)
        if len(date_str) == 4 and date_str.isdigit():
            try:
                day = int(date_str[:2])
                month = int(date_str[2:4])
                year = datetime.now().year
                return date(year, month, day)
            except ValueError:
                return None
        
        # Handle DD/MM format
        if len(date_str) == 5 and '/' in date_str:
            try:
                day, month = date_str.split('/')
                year = datetime.now().year
                return date(year, int(month), int(day))
            except ValueError:
                return None
        
        # Handle YYYY-MM-DD format
        if len(date_str) == 10 and '-' in date_str:
            try:
                return datetime.strptime(date_str, '%Y-%m-%d').date()
            except ValueError:
                return None
        
        return None

    try:
        # Get filter parameters
        start_date_str = request.GET.get('start_date', '')
        end_date_str = request.GET.get('end_date', '')
        
        # Parse dates with DDMM support
        today = date.today()
        start_date = parse_date(start_date_str)
        end_date = parse_date(end_date_str)
        
        # Set default dates if parsing failed or not provided
        if not start_date:
            start_date = today.replace(day=1)  # First day of current month
        if not end_date:
            end_date = today

        # Create workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "Financial Report"

        # Define styles
        header_font = Font(name='Arial', size=12, bold=True, color='FFFFFF')
        normal_font = Font(name='Arial', size=10)
        title_font = Font(name='Arial', size=14, bold=True)
        highlight_font = Font(name='Arial', size=11, bold=True, color='2E8B57')
        loss_font = Font(name='Arial', size=11, bold=True, color='FF0000')
        currency_format = '#,##0.00'
        
        # Color schemes
        header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
        sales_fill = PatternFill(start_color="E6F2FF", end_color="E6F2FF", fill_type="solid")
        purchase_fill = PatternFill(start_color="FFE6E6", end_color="FFE6E6", fill_type="solid")
        profit_fill = PatternFill(start_color="E6FFE6", end_color="E6FFE6", fill_type="solid")
        receivables_fill = PatternFill(start_color="FFF0E6", end_color="FFF0E6", fill_type="solid")
        payables_fill = PatternFill(start_color="F0E6FF", end_color="F0E6FF", fill_type="solid")
        
        thin_border = Border(
            left=Side(style='thin'),
            right=Side(style='thin'),
            top=Side(style='thin'),
            bottom=Side(style='thin')
        )

        # Title Section
        ws.merge_cells('A1:F1')
        ws['A1'] = "PHARMACY FINANCIAL REPORT"
        ws['A1'].font = title_font
        ws['A1'].alignment = Alignment(horizontal='center')
        
        ws.merge_cells('A2:F2')
        ws['A2'] = f"Date Range: {start_date.strftime('%d-%m-%Y')} to {end_date.strftime('%d-%m-%Y')}"
        ws['A2'].font = Font(bold=True)
        ws['A2'].alignment = Alignment(horizontal='center')
        
        ws.merge_cells('A3:F3')
        ws['A3'] = f"Generated: {datetime.now().strftime('%d-%m-%Y %H:%M')}"
        ws['A3'].alignment = Alignment(horizontal='center')

        # SECTION 1: Calculate Financial Metrics
        
        # Gross Sales
        sales_invoices = SalesInvoiceMaster.objects.filter(
            sales_invoice_date__range=[start_date, end_date]
        )
        gross_sales = SalesMaster.objects.filter(
            sales_invoice_no__in=sales_invoices
        ).aggregate(total=Sum('sale_total_amount'))['total'] or 0

        # Gross Purchases
        purchase_invoices = InvoiceMaster.objects.filter(
            invoice_date__range=[start_date, end_date]
        )
        gross_purchases = purchase_invoices.aggregate(total=Sum('invoice_total'))['total'] or 0

        # Sales Returns
        sales_returns = ReturnSalesMaster.objects.filter(
            return_sales_invoice_no__return_sales_invoice_date__range=[start_date, end_date]
        ).aggregate(total=Sum('return_sale_total_amount'))['total'] or 0

        # Purchase Returns
        purchase_returns = ReturnPurchaseMaster.objects.filter(
            returninvoiceid__returninvoice_date__range=[start_date, end_date]
        ).aggregate(total=Sum('returntotal_amount'))['total'] or 0

        # Net Calculations
        net_sales = gross_sales - sales_returns
        net_purchases = gross_purchases - purchase_returns
        gross_profit = net_sales - net_purchases

        # SECTION 2: Financial Summary Table
        current_row = 5
        
        # Table Headers
        headers = ['FINANCIAL METRIC', 'AMOUNT (₹)']
        for col, header in enumerate(headers, 1):
            cell = ws.cell(row=current_row, column=col, value=header)
            cell.font = header_font
            cell.fill = header_fill
            cell.border = thin_border
            cell.alignment = Alignment(horizontal='center')

        current_row += 1

        # Financial Data
        financial_data = [
            ('Gross Sales', gross_sales, sales_fill),
            ('Gross Purchases', gross_purchases, purchase_fill),
            ('Sales Returns', sales_returns, sales_fill),
            ('Purchase Returns', purchase_returns, purchase_fill),
            ('Net Sales (After Returns)', net_sales, sales_fill),
            ('Net Purchases (After Returns)', net_purchases, purchase_fill),
            ('Gross Profit', gross_profit, profit_fill),
        ]

        for metric, amount, fill_color in financial_data:
            ws.cell(row=current_row, column=1, value=metric).font = normal_font
            ws.cell(row=current_row, column=1).border = thin_border
            ws.cell(row=current_row, column=1).fill = fill_color
            
            amount_cell = ws.cell(row=current_row, column=2, value=float(amount))
            amount_cell.number_format = currency_format
            amount_cell.border = thin_border
            amount_cell.fill = fill_color
            
            # Highlight profit/loss
            if metric == 'Gross Profit':
                amount_cell.font = highlight_font if amount >= 0 else loss_font
            else:
                amount_cell.font = normal_font
                
            current_row += 1

        current_row += 2  # Add spacing

        # SECTION 3: Monthly Sales Trend (Past 12 Months)
        ws.merge_cells(f'A{current_row}:F{current_row}')
        title_cell = ws.cell(row=current_row, column=1, value="Monthly Sales Trend (Past 12 Months)")
        title_cell.font = header_font
        title_cell.fill = header_fill
        title_cell.alignment = Alignment(horizontal='center')
        current_row += 1

        # Calculate monthly sales for past 12 months
        monthly_data = []
        for i in range(11, -1, -1):
            month_date = today.replace(day=1) - timedelta(days=30*i)
            month_start = month_date.replace(day=1)
            if month_start.month == 12:
                month_end = month_start.replace(year=month_start.year+1, month=1, day=1) - timedelta(days=1)
            else:
                month_end = month_start.replace(month=month_start.month+1, day=1) - timedelta(days=1)
            
            month_sales = SalesMaster.objects.filter(
                sales_invoice_no__sales_invoice_date__range=[month_start, month_end]
            ).aggregate(total=Sum('sale_total_amount'))['total'] or 0
            
            monthly_data.append({
                'month': month_start.strftime('%b %Y'),
                'sales': month_sales
            })

        # Monthly Sales Headers
        monthly_headers = ['Month', 'Sales Amount (₹)']
        for col, header in enumerate(monthly_headers, 1):
            cell = ws.cell(row=current_row, column=col, value=header)
            cell.font = header_font
            cell.fill = sales_fill
            cell.border = thin_border
            cell.alignment = Alignment(horizontal='center')
        current_row += 1

        # Monthly Sales Data
        for data in monthly_data:
            ws.cell(row=current_row, column=1, value=data['month']).border = thin_border
            ws.cell(row=current_row, column=1).fill = sales_fill
            
            sales_cell = ws.cell(row=current_row, column=2, value=float(data['sales']))
            sales_cell.number_format = currency_format
            sales_cell.border = thin_border
            sales_cell.fill = sales_fill
            
            current_row += 1

        current_row += 2  # Add spacing

        # SECTION 4: Outstanding Receivables (Top Customers)
        ws.merge_cells(f'A{current_row}:F{current_row}')
        title_cell = ws.cell(row=current_row, column=1, value="Outstanding Receivables (Top Customers)")
        title_cell.font = header_font
        title_cell.fill = receivables_fill
        title_cell.alignment = Alignment(horizontal='center')
        current_row += 1

        # Calculate outstanding receivables
        receivables_data = []
        total_receivables = 0
        
        for invoice in SalesInvoiceMaster.objects.all():
            balance = invoice.balance_due
            if balance > 0:
                receivables_data.append({
                    'customer': invoice.customerid.customer_name,
                    'amount': balance
                })
                total_receivables += balance

        # Sort by amount descending and take top 10
        receivables_data.sort(key=lambda x: x['amount'], reverse=True)
        top_receivables = receivables_data[:10]

        # Receivables Headers
        receivables_headers = ['Customer', 'Outstanding Amount (₹)']
        for col, header in enumerate(receivables_headers, 1):
            cell = ws.cell(row=current_row, column=col, value=header)
            cell.font = header_font
            cell.fill = receivables_fill
            cell.border = thin_border
            cell.alignment = Alignment(horizontal='center')
        current_row += 1

        # Receivables Data
        if top_receivables:
            for data in top_receivables:
                ws.cell(row=current_row, column=1, value=data['customer']).border = thin_border
                ws.cell(row=current_row, column=1).fill = receivables_fill
                
                amount_cell = ws.cell(row=current_row, column=2, value=float(data['amount']))
                amount_cell.number_format = currency_format
                amount_cell.border = thin_border
                amount_cell.fill = receivables_fill
                
                current_row += 1
        else:
            ws.merge_cells(f'A{current_row}:B{current_row}')
            ws.cell(row=current_row, column=1, value="No outstanding receivables").alignment = Alignment(horizontal='center')
            ws.cell(row=current_row, column=1).font = Font(italic=True)
            current_row += 1

        # Total Receivables
        ws.merge_cells(f'A{current_row}:B{current_row}')
        total_cell = ws.cell(row=current_row, column=1, value=f"Total Receivables: ₹{total_receivables:,.2f}")
        total_cell.font = highlight_font
        total_cell.alignment = Alignment(horizontal='right')
        current_row += 2

        # SECTION 5: Outstanding Payables (Top Suppliers)
        ws.merge_cells(f'A{current_row}:F{current_row}')
        title_cell = ws.cell(row=current_row, column=1, value="Outstanding Payables (Top Suppliers)")
        title_cell.font = header_font
        title_cell.fill = payables_fill
        title_cell.alignment = Alignment(horizontal='center')
        current_row += 1

        # Calculate outstanding payables
        payables_data = []
        total_payables = 0
        
        for invoice in InvoiceMaster.objects.all():
            balance = invoice.balance_due
            if balance > 0:
                payables_data.append({
                    'supplier': invoice.supplierid.supplier_name,
                    'amount': balance
                })
                total_payables += balance

        # Sort by amount descending and take top 10
        payables_data.sort(key=lambda x: x['amount'], reverse=True)
        top_payables = payables_data[:10]

        # Payables Headers
        payables_headers = ['Supplier', 'Outstanding Amount (₹)']
        for col, header in enumerate(payables_headers, 1):
            cell = ws.cell(row=current_row, column=col, value=header)
            cell.font = header_font
            cell.fill = payables_fill
            cell.border = thin_border
            cell.alignment = Alignment(horizontal='center')
        current_row += 1

        # Payables Data
        if top_payables:
            for data in top_payables:
                ws.cell(row=current_row, column=1, value=data['supplier']).border = thin_border
                ws.cell(row=current_row, column=1).fill = payables_fill
                
                amount_cell = ws.cell(row=current_row, column=2, value=float(data['amount']))
                amount_cell.number_format = currency_format
                amount_cell.border = thin_border
                amount_cell.fill = payables_fill
                
                current_row += 1
        else:
            ws.merge_cells(f'A{current_row}:B{current_row}')
            ws.cell(row=current_row, column=1, value="No outstanding payables").alignment = Alignment(horizontal='center')
            ws.cell(row=current_row, column=1).font = Font(italic=True)
            current_row += 1

        # Total Payables
        ws.merge_cells(f'A{current_row}:B{current_row}')
        total_cell = ws.cell(row=current_row, column=1, value=f"Total Payables: ₹{total_payables:,.2f}")
        total_cell.font = highlight_font
        total_cell.alignment = Alignment(horizontal='right')

        # SECTION 6: Additional Financial Ratios (Bonus Section)
        current_row += 3
        
        ws.merge_cells(f'A{current_row}:F{current_row}')
        title_cell = ws.cell(row=current_row, column=1, value="Financial Ratios & Analysis")
        title_cell.font = header_font
        title_cell.fill = header_fill
        title_cell.alignment = Alignment(horizontal='center')
        current_row += 1

        # Calculate ratios
        profit_margin = (gross_profit / net_sales * 100) if net_sales > 0 else 0
        collection_efficiency = ((net_sales - total_receivables) / net_sales * 100) if net_sales > 0 else 0
        payment_efficiency = ((net_purchases - total_payables) / net_purchases * 100) if net_purchases > 0 else 0

        ratios_data = [
            ('Gross Profit Margin', f'{profit_margin:.1f}%'),
            ('Collection Efficiency', f'{collection_efficiency:.1f}%'),
            ('Payment Efficiency', f'{payment_efficiency:.1f}%'),
            ('Net Cash Position', f'₹{(total_receivables - total_payables):,.2f}'),
        ]

        ratio_headers = ['Ratio', 'Value']
        for col, header in enumerate(ratio_headers, 1):
            cell = ws.cell(row=current_row, column=col, value=header)
            cell.font = header_font
            cell.fill = PatternFill(start_color="808080", end_color="808080", fill_type="solid")
            cell.border = thin_border
            cell.alignment = Alignment(horizontal='center')
        current_row += 1

        for ratio, value in ratios_data:
            ws.cell(row=current_row, column=1, value=ratio).border = thin_border
            ws.cell(row=current_row, column=2, value=value).border = thin_border
            ws.cell(row=current_row, column=2).alignment = Alignment(horizontal='center')
            current_row += 1

        # FIXED: Safe column width adjustment
        # Manually set column widths instead of auto-adjusting
        column_widths = {
            'A': 35,  # Metric names
            'B': 20,  # Amounts
            'C': 15,  # Extra columns for merged cells
            'D': 15,
            'E': 15,
            'F': 15
        }
        
        for col_letter, width in column_widths.items():
            ws.column_dimensions[col_letter].width = width

        # Create response
        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        filename = f"financial_report_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        
        wb.save(response)
        return response

    except Exception as e:
        import traceback
        error_details = traceback.format_exc()
        print(f"Financial Excel generation error: {str(e)}")
        print(f"Error details: {error_details}")
        
        from django.http import JsonResponse
        return JsonResponse({
            'error': f'Failed to generate Financial Excel: {str(e)}',
            'details': 'Check the date format. Use DDMM, DD/MM, or YYYY-MM-DD format'
        }, status=500)

# Finance payment function
@login_required
def payment_list(request):
        
    paginator = Paginator(payments, 20)
    page_number = request.GET.get('page')
    payments = paginator.get_page(page_number)
    
    context = {
        'payments': payments,
        'title': 'Payments'
    }
    return render(request, 'finance/payment_list.html', context)

@login_required

def add_payment(request):
    from django.shortcuts import render, get_object_or_404, redirect
    from django.urls import reverse
    from .forms import PaymentForm
    if request.method == "POST":
        form = PaymentForm(request.POST)
        if form.is_valid():
            form.save()
            return redirect('payment_list')
    else:
        form = PaymentForm()
    
    context = {
        'form': form,
        'title': 'Add Payment',
    }
    return render(request, 'finance/payment_form.html', context)

@login_required

# Edit payment
def edit_payment(request, payment_id):
    from django.shortcuts import render, get_object_or_404, redirect
    from django.urls import reverse
    from .forms import PaymentForm
    payment = get_object_or_404(id=payment_id)
    title = "Edit Payment"

    if request.method == "POST":
        form = PaymentForm(request.POST, instance=payment)
        if form.is_valid():
            form.save()
            return redirect('payment_list')
    else:
        form = PaymentForm(instance=payment)

    context = {
        'form': form,
        'title': title,
        'payment': payment,
    }
    return render(request, 'finance/payment_form.html', context)


@login_required
def payment_confirm_delete(request):

    from django.shortcuts import render, get_object_or_404, redirect
    from django.urls import reverse
    from .models import Payment  # make sure Payment model is imported

    payment = get_object_or_404(Payment, id=payment_id)
    title = "Delete Payment"

    if request.method == "POST":
        payment.delete()
        return redirect(reverse('payment_list'))  # redirects back to your payment list page

    context = {
        'payment': payment,
        'title': title,
    }
    return render(request, 'finance/payment_confirm_delete.html', context)


def export_payments_excel(request):
    import openpyxl
        # Create workbook and worksheet
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Payments"

    # Add header row
    ws.append([
        "Payment ID", "Date", "Amount", "Method", "Description", "Reference", "Supplier", "Invoice No"
    ])

    # Fetch all payments
    
    for payment in payments:
        ws.append([
            payment.payment_id,
            payment.payment_date.strftime("%d-%m-%Y"),
            float(payment.payment_amount),
            payment.payment_method,
            payment.payment_description or "",
            payment.payment_reference or "",
            payment.supplier.pharmacyname if payment.supplier else "",
            payment.invoice.invoice_no if payment.invoice else ""
        ])

    # Prepare response
    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename=payments.xlsx'

    wb.save(response)
    return response


@login_required
def export_payments_pdf(request):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
        # Create HTTP response with PDF headers
    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="payments.pdf"'

    # Create PDF canvas
    pdf = canvas.Canvas(response, pagesize=A4)
    width, height = A4

    # Title
    pdf.setFont("Helvetica-Bold", 16)
    pdf.drawString(200, height - 50, "Payments Report")

    # Table headers
    pdf.setFont("Helvetica-Bold", 12)
    headers = ["ID", "Date", "Amount", "Method", "Supplier", "Invoice No", "Description"]
    x_offsets = [40, 80, 150, 220, 300, 380, 460]
    y = height - 80
    for x, header in zip(x_offsets, headers):
        pdf.drawString(x, y, header)

    # Fetch payments
        pdf.setFont("Helvetica", 10)
    y -= 20

    for payment in payments:
        pdf.drawString(x_offsets[0], y, str(payment.payment_id))
        pdf.drawString(x_offsets[1], y, payment.payment_date.strftime("%d-%m-%Y"))
        pdf.drawString(x_offsets[2], y, f"₹{payment.payment_amount:.2f}")
        pdf.drawString(x_offsets[3], y, payment.payment_method)
        pdf.drawString(x_offsets[4], y, payment.supplier.pharmaname if payment.supplier else "")
        pdf.drawString(x_offsets[5], y, payment.invoice.invoice_no if payment.invoice else "")
        pdf.drawString(x_offsets[6], y, payment.payment_description or "")

        y -= 20
        if y < 50:  # create new page if space is low
            pdf.showPage()
            pdf.setFont("Helvetica", 10)
            y = height - 50

    pdf.save()
    return response




#finance recipte function
@login_required
def receipt_list(request):
    receipts = SalesInvoicePaid.objects.all().order_by('-receipt_date')
    
    paginator = Paginator(receipts, 20)
    page_number = request.GET.get('page')
    receipts = paginator.get_page(page_number)
    
    context = {
        'receipts': receipts,
        'title': 'Receipts'
    }
    return render(request, 'finance/receipt_list.html', context)



# Removed duplicate add_receipt function - using the one above instead



@login_required
def edit_receipt(request, pk):
    return JsonResponse({'status': 'ok'})

@login_required
def delete_receipt(request, pk):
    return JsonResponse({'status': 'ok'})



@login_required
def export_sales_excel(request):
    """
    Export sales data to Excel using OpenPyXL - Handles DDMM date format
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
    from django.http import HttpResponse
    from datetime import datetime, date
    from .models import SalesMaster, SalesInvoiceMaster, CustomerMaster
    from django.db.models import Sum, Count, Avg
    import io

    def parse_date(date_str):
        """Parse date from various formats including DDMM"""
        if not date_str:
            return None
        
        # Handle empty string
        if not date_str.strip():
            return None
            
        # Handle DDMM format (4 digits)
        if len(date_str) == 4 and date_str.isdigit():
            try:
                day = int(date_str[:2])
                month = int(date_str[2:4])
                year = datetime.now().year
                return date(year, month, day)
            except ValueError:
                return None
        
        # Handle DD/MM format
        if len(date_str) == 5 and '/' in date_str:
            try:
                day, month = date_str.split('/')
                year = datetime.now().year
                return date(year, int(month), int(day))
            except ValueError:
                return None
        
        # Handle YYYY-MM-DD format
        if len(date_str) == 10 and '-' in date_str:
            try:
                return datetime.strptime(date_str, '%Y-%m-%d').date()
            except ValueError:
                return None
        
        # Handle DD-MM-YYYY format
        if len(date_str) == 10 and '-' in date_str:
            try:
                return datetime.strptime(date_str, '%d-%m-%Y').date()
            except ValueError:
                return None
        
        return None

    try:
        # Get filter parameters
        start_date_str = request.GET.get('start_date', '')
        end_date_str = request.GET.get('end_date', '')
        customer_id = request.GET.get('customer_id', '')
        
        # Parse dates with DDMM support
        today = date.today()
        start_date = parse_date(start_date_str)
        end_date = parse_date(end_date_str)
        
        # Set default dates if parsing failed or not provided
        if not start_date:
            start_date = today.replace(day=1)  # First day of current month
            
        if not end_date:
            end_date = today

        print(f"Date range: {start_date} to {end_date}")  # Debug log

        # Get sales data
        sales_data = SalesMaster.objects.filter(
            sales_invoice_no__sales_invoice_date__range=[start_date, end_date]
        ).select_related(
            'sales_invoice_no', 
            'sales_invoice_no__customerid',
            'productid'
        )

        if customer_id:
            sales_data = sales_data.filter(sales_invoice_no__customerid=customer_id)

        # Create workbook and worksheet
        wb = Workbook()
        ws = wb.active
        ws.title = "Sales Report"

        # Define styles
        header_font = Font(name='Arial', size=12, bold=True, color='FFFFFF')
        normal_font = Font(name='Arial', size=10)
        title_font = Font(name='Arial', size=14, bold=True)
        header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
        currency_format = '#,##0.00'
        
        thin_border = Border(
            left=Side(style='thin'),
            right=Side(style='thin'),
            top=Side(style='thin'),
            bottom=Side(style='thin')
        )

        # Title and headers
        ws.merge_cells('A1:I1')
        ws['A1'] = "PHARMACY SALES REPORT"
        ws['A1'].font = title_font
        ws['A1'].alignment = Alignment(horizontal='center')
        
        ws.merge_cells('A2:I2')
        ws['A2'] = f"Report Period: {start_date.strftime('%d-%m-%Y')} to {end_date.strftime('%d-%m-%Y')}"
        ws['A2'].font = Font(bold=True)
        ws['A2'].alignment = Alignment(horizontal='center')
        
        ws.merge_cells('A3:I3')
        ws['A3'] = f"Generated on: {datetime.now().strftime('%d-%m-%Y %H:%M')}"
        ws['A3'].alignment = Alignment(horizontal='center')
        
        if customer_id:
            customer = CustomerMaster.objects.filter(customerid=customer_id).first()
            if customer:
                ws.merge_cells('A4:I4')
                ws['A4'] = f"Customer: {customer.customer_name}"
                ws['A4'].alignment = Alignment(horizontal='center')

        # Column headers
        headers = [
            'S.No', 'Invoice No', 'Date', 'Customer', 'Product', 
            'Batch No', 'Quantity', 'Rate (₹)', 'Amount (₹)'
        ]
        
        header_row = 6
        for col, header in enumerate(headers, 1):
            cell = ws.cell(row=header_row, column=col)
            cell.value = header
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal='center', vertical='center')
            cell.border = thin_border

        # Data rows
        row_num = header_row + 1
        total_amount = 0
        serial_number = 1
        
        for sale in sales_data:
            # Serial number
            ws.cell(row=row_num, column=1, value=serial_number)
            ws.cell(row=row_num, column=1).alignment = Alignment(horizontal='center')
            
            # Invoice details
            ws.cell(row=row_num, column=2, value=sale.sales_invoice_no.sales_invoice_no)
            ws.cell(row=row_num, column=3, value=sale.sales_invoice_no.sales_invoice_date.strftime('%d-%m-%Y'))
            
            # Customer
            ws.cell(row=row_num, column=4, value=sale.sales_invoice_no.customerid.customer_name)
            
            # Product details
            ws.cell(row=row_num, column=5, value=sale.product_name)
            ws.cell(row=row_num, column=6, value=sale.product_batch_no)
            
            # Numeric values
            ws.cell(row=row_num, column=7, value=float(sale.sale_quantity))
            ws.cell(row=row_num, column=7).alignment = Alignment(horizontal='center')
            
            ws.cell(row=row_num, column=8, value=float(sale.sale_rate))
            ws.cell(row=row_num, column=8).number_format = currency_format
            
            ws.cell(row=row_num, column=9, value=float(sale.sale_total_amount))
            ws.cell(row=row_num, column=9).number_format = currency_format
            
            # Add borders to all cells
            for col in range(1, len(headers) + 1):
                ws.cell(row=row_num, column=col).border = thin_border
                if col not in [1, 7]:  # Center align serial number and quantity
                    ws.cell(row=row_num, column=col).alignment = Alignment(horizontal='left', vertical='center')
            
            total_amount += float(sale.sale_total_amount)
            serial_number += 1
            row_num += 1

        # Summary section
        if row_num > header_row + 1:
            # Empty row
            row_num += 1
            
            # Total row
            ws.merge_cells(f'A{row_num}:H{row_num}')
            total_cell = ws.cell(row=row_num, column=1, value="TOTAL AMOUNT:")
            total_cell.font = Font(bold=True, size=12)
            total_cell.alignment = Alignment(horizontal='right')
            
            amount_cell = ws.cell(row=row_num, column=9, value=total_amount)
            amount_cell.font = Font(bold=True, size=12)
            amount_cell.number_format = currency_format
            
            # Add border to total row
            for col in range(1, len(headers) + 1):
                ws.cell(row=row_num, column=col).border = thin_border
                ws.cell(row=row_num, column=col).fill = PatternFill(start_color="FFFF00", end_color="FFFF00", fill_type="solid")

            # Statistics row
            row_num += 1
            ws.merge_cells(f'A{row_num}:H{row_num}')
            stats_cell = ws.cell(row=row_num, column=1, value=f"Total Records: {serial_number - 1}")
            stats_cell.font = Font(bold=True)
            stats_cell.alignment = Alignment(horizontal='right')

        else:
            # No data message
            ws.merge_cells(f'A{row_num}:I{row_num}')
            ws.cell(row=row_num, column=1, value="No sales data found for the selected period.")
            ws.cell(row=row_num, column=1).alignment = Alignment(horizontal='center')
            ws.cell(row=row_num, column=1).font = Font(italic=True, color="FF0000")

        # Auto-adjust column widths
        column_widths = {
            'A': 8,   # S.No
            'B': 15,  # Invoice No
            'C': 12,  # Date
            'D': 25,  # Customer
            'E': 35,  # Product
            'F': 15,  # Batch No
            'G': 10,  # Quantity
            'H': 12,  # Rate
            'I': 15   # Amount
        }
        
        for col, width in column_widths.items():
            ws.column_dimensions[col].width = width

        # Freeze header row
        ws.freeze_panes = ws['A7']

        # Create response
        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        filename = f"sales_report_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        
        # Save workbook to response
        wb.save(response)
        return response

    except Exception as e:
        import traceback
        error_details = traceback.format_exc()
        print(f"Excel generation error: {str(e)}")
        print(f"Error details: {error_details}")
        
        from django.http import JsonResponse
        return JsonResponse({
            'error': f'Failed to generate Excel: {str(e)}',
            'details': 'Check the date format. Use DDMM, DD/MM, or YYYY-MM-DD format'
        }, status=500)
# Sale Rate Management Views

@login_required
def add_sale_rate(request):
    if request.method == 'POST':
        form = SaleRateForm(request.POST)
        if form.is_valid():
            rate = form.save()
            messages.success(request, f"Sale rate for {rate.productid.product_name} batch {rate.product_batch_no} added successfully!")
            return redirect('sale_rate_list')
    else:
        form = SaleRateForm()
    
    context = {
        'form': form,
        'title': 'Add Sale Rate'
    }
    return render(request, 'rates/sale_rate_form.html', context)

@login_required
def update_sale_rate(request, pk):
    rate = get_object_or_404(SaleRateMaster, id=pk)
    
    if request.method == 'POST':
        form = SaleRateForm(request.POST, instance=rate)
        if form.is_valid():
            form.save()
            messages.success(request, f"Sale rate for {rate.productid.product_name} batch {rate.product_batch_no} updated successfully!")
            return redirect('sale_rate_list')
    else:
        form = SaleRateForm(instance=rate)
    
    context = {
        'form': form,
        'rate': rate,
        'title': 'Update Sale Rate'
    }
    return render(request, 'rates/sale_rate_form.html', context)

@login_required
def delete_sale_rate(request, pk):
    if not request.user.user_type.lower() in ['admin']:
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('sale_rate_list')
        
    rate = get_object_or_404(SaleRateMaster, id=pk)
    
    if request.method == 'POST':
        product_name = rate.productid.product_name
        batch_no = rate.product_batch_no
        try:
            rate.delete()
            messages.success(request, f"Sale rate for {product_name} batch {batch_no} deleted successfully!")
        except Exception as e:
            messages.error(request, f"Cannot delete sale rate. Error: {str(e)}")
        return redirect('sale_rate_list')
    
    context = {
        'rate': rate,
        'title': 'Delete Sale Rate'
    }
    return render(request, 'rates/sale_rate_confirm_delete.html', context)

@login_required
def get_product_rates_api(request):
    product_id = request.GET.get('product_id')
    batch_no = request.GET.get('batch_no')
    
    if not product_id:
        return JsonResponse({'error': 'Product ID is required'}, status=400)
    
    try:
        # Get batch-specific rates if batch number is provided
        if batch_no:
            try:
                rate = SaleRateMaster.objects.get(productid=product_id, product_batch_no=batch_no)
                return JsonResponse({
                    'success': True,
                    'rate_A': float(rate.rate_A or 0),
                    'rate_B': float(rate.rate_B or 0),
                    'rate_C': float(rate.rate_C or 0)
                })
            except SaleRateMaster.DoesNotExist:
                pass
        
        # Get all rates for the product
        rates = SaleRateMaster.objects.filter(productid=product_id)
        if rates.exists():
            rate_data = []
            for rate in rates:
                rate_data.append({
                    'batch_no': rate.product_batch_no,
                    'rate_A': float(rate.rate_A or 0),
                    'rate_B': float(rate.rate_B or 0),
                    'rate_C': float(rate.rate_C or 0)
                })
            return JsonResponse({
                'success': True,
                'rates': rate_data
            })
        else:
            return JsonResponse({
                'success': False,
                'message': 'No rates found for this product'
            })
            
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)
    

    #finance payment pdf and excel view

  
@login_required
def export_payments_pdf(request, payment_type=None, start_date=None, end_date=None):
    from django.http import HttpResponse
    from django.template.loader import render_to_string
    from django.shortcuts import get_object_or_404
    from django.utils import timezone
    from reportlab.lib.pagesizes import letter, A4
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib import colors
    from reportlab.lib.units import inch
    from io import BytesIO
    from .models import InvoicePaid, SalesInvoicePaid
    from datetime import datetime, timedelta
    
    # Get filter parameters from request
    payment_type = request.GET.get('payment_type', 'all')
    start_date_str = request.GET.get('start_date')
    end_date_str = request.GET.get('end_date')
    
    # Set default date range if not provided (last 30 days)
    if not start_date_str:
        start_date = timezone.now().date() - timedelta(days=30)
    else:
        start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
    
    if not end_date_str:
        end_date = timezone.now().date()
    else:
        end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
    
    # Create response object
    response = HttpResponse(content_type='application/pdf')
    filename = f"payments_report_{timezone.now().strftime('%Y%m%d_%H%M%S')}.pdf"
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    
    # Create PDF buffer
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, topMargin=1*inch, bottomMargin=1*inch)
    elements = []
    
    # Get styles
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        'CustomTitle',
        parent=styles['Heading1'],
        fontSize=16,
        spaceAfter=30,
        alignment=1,  # Center aligned
    )
    heading_style = ParagraphStyle(
        'CustomHeading',
        parent=styles['Heading2'],
        fontSize=12,
        spaceAfter=12,
    )
    normal_style = styles['Normal']
    
    # Title
    title = Paragraph("Payments Report", title_style)
    elements.append(title)
    
    # Date range info
    date_info = Paragraph(f"Period: {start_date} to {end_date}", normal_style)
    elements.append(date_info)
    elements.append(Spacer(1, 20))
    
    # Collect data based on payment type
    all_data = []
    total_amount = 0
    
    if payment_type in ['all', 'purchase']:
        # Purchase Payments (InvoicePaid)
        purchase_payments = InvoicePaid.objects.filter(
            payment_date__range=[start_date, end_date]
        ).select_related('ip_invoiceid__supplierid')
        
        for payment in purchase_payments:
            all_data.append({
                'date': payment.payment_date,
                'type': 'Purchase Payment',
                'reference': f"Invoice #{payment.ip_invoiceid.invoice_no}",
                'party': payment.ip_invoiceid.supplierid.supplier_name,
                'amount': payment.payment_amount,
                'mode': payment.payment_mode or 'N/A',
                'ref_no': payment.payment_ref_no or 'N/A'
            })
            total_amount += payment.payment_amount
    
    if payment_type in ['all', 'sales']:
        # Sales Payments (SalesInvoicePaid)
        sales_payments = SalesInvoicePaid.objects.filter(
            sales_payment_date__range=[start_date, end_date]
        ).select_related('sales_ip_invoice_no__customerid')
        
        for payment in sales_payments:
            all_data.append({
                'date': payment.sales_payment_date.date(),
                'type': 'Sales Receipt',
                'reference': f"Sales Invoice #{payment.sales_ip_invoice_no.sales_invoice_no}",
                'party': payment.sales_ip_invoice_no.customerid.customer_name,
                'amount': payment.sales_payment_amount,
                'mode': payment.sales_payment_mode,
                'ref_no': payment.sales_payment_ref_no
            })
            total_amount += payment.sales_payment_amount
    
    if payment_type in ['all', 'other']:
        # Other Payments (PaymentMaster)
        other_payments = PaymentMaster.objects.filter(
            payment_date__range=[start_date, end_date]
        )
        
        for payment in other_payments:
            party_name = payment.supplier.supplier_name if payment.supplier else 'N/A'
            reference = f"Payment #{payment.payment_id}"
            if payment.invoice:
                reference = f"Invoice #{payment.invoice.invoice_no}"
            
            all_data.append({
                'date': payment.payment_date,
                'type': 'Other Payment',
                'reference': reference,
                'party': party_name,
                'amount': payment.payment_amount,
                'mode': payment.payment_method,
                'ref_no': payment.payment_reference or 'N/A'
            })
            total_amount += payment.payment_amount
        
        # Receipts (using SalesInvoicePaid)
        receipts = SalesInvoicePaid.objects.all()
        
        for receipt in receipts:
            party_name = receipt.customer.customer_name if receipt.customer else 'N/A'
            reference = f"Receipt #{receipt.receipt_id}"
            if receipt.sales_invoice:
                reference = f"Sales Invoice #{receipt.sales_invoice.sales_invoice_no}"
            
            all_data.append({
                'date': receipt.receipt_date,
                'type': 'Other Receipt',
                'reference': reference,
                'party': party_name,
                'amount': receipt.receipt_amount,
                'mode': receipt.receipt_method,
                'ref_no': receipt.receipt_reference or 'N/A'
            })
            total_amount += receipt.receipt_amount
    
    # Sort data by date
    all_data.sort(key=lambda x: x['date'])
    
    # Create table data
    table_data = []
    
    # Table headers
    headers = ['Date', 'Type', 'Reference', 'Party', 'Amount (₹)', 'Mode', 'Ref No.']
    table_data.append(headers)
    
    # Add data rows
    for item in all_data:
        row = [
            item['date'].strftime('%d-%m-%Y'),
            item['type'],
            item['reference'],
            item['party'],
            f"₹{item['amount']:,.2f}",
            item['mode'],
            item['ref_no']
        ]
        table_data.append(row)
    
    # Add total row
    if all_data:
        table_data.append([''] * 4 + [f"₹{total_amount:,.2f}"] + [''] * 2)
    
    # Create table
    if table_data:
        table = Table(table_data, repeatRows=1)
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 10),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
            ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
            ('TEXTCOLOR', (0, 1), (-1, -1), colors.black),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('TOPPADDING', (0, 1), (-1, -1), 6),
            ('BOTTOMPADDING', (0, 1), (-1, -1), 6),
            ('GRID', (0, 0), (-1, -1), 1, colors.black),
            ('ALIGN', (4, 1), (4, -1), 'RIGHT'),  # Amount column right aligned
            ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),  # Total row bold
            ('BACKGROUND', (0, -1), (-1, -1), colors.lightgrey),  # Total row background
        ]))
        elements.append(table)
    else:
        no_data = Paragraph("No payments found for the selected criteria.", normal_style)
        elements.append(no_data)
    
    # Summary
    elements.append(Spacer(1, 20))
    summary_text = f"Total Payments: {len(all_data)} transactions, Total Amount: ₹{total_amount:,.2f}"
    summary = Paragraph(summary_text, heading_style)
    elements.append(summary)
    
    # Generate PDF
    doc.build(elements)
    
    # Get PDF value and return response
    pdf = buffer.getvalue()
    buffer.close()
    response.write(pdf)
    
    return response

@login_required
def export_receipts_pdf(request):
    """
    Export receipts data to PDF with print styling
    """
    # Get filter parameters from request
    receipt_type = request.GET.get('receipt_type', 'all')
    start_date_str = request.GET.get('start_date')
    end_date_str = request.GET.get('end_date')
    customer_id = request.GET.get('customer')
    
    # Set default date range if not provided (last 30 days)
    if not start_date_str:
        start_date = timezone.now().date() - timedelta(days=30)
    else:
        start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
    
    if not end_date_str:
        end_date = timezone.now().date()
    else:
        end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
    
    # Create response object
    response = HttpResponse(content_type='application/pdf')
    filename = f"receipts_report_{timezone.now().strftime('%Y%m%d_%H%M%S')}.pdf"
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    
    # Create PDF buffer
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, topMargin=0.5*inch, bottomMargin=0.5*inch)
    elements = []
    
    # Get styles
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        'CustomTitle',
        parent=styles['Heading1'],
        fontSize=14,
        spaceAfter=20,
        alignment=1,  # Center
        textColor=colors.HexColor('#2E86AB'),
    )
    
    header_style = ParagraphStyle(
        'HeaderStyle',
        parent=styles['Normal'],
        fontSize=10,
        spaceAfter=6,
        alignment=0,  # Left
        textColor=colors.HexColor('#333333'),
    )
    
    # Company Header (for print)
    company_header = [
        Paragraph("<b>PHARMACY MANAGEMENT SYSTEM</b>", title_style),
        Paragraph("Receipts Report", styles['Heading2']),
    ]
    
    # Title with filters info
    title_text = "RECEIPTS REPORT"
    if receipt_type != 'all':
        title_text += f" - {receipt_type.upper()} RECEIPTS"
    
    elements.extend(company_header)
    
    # Report details
    details_table_data = [
        ['Report Period:', f"{start_date} to {end_date}"],
        ['Generated On:', timezone.now().strftime('%d-%m-%Y %H:%M')],
    ]
    
    if customer_id:
        customer = CustomerMaster.objects.filter(customerid=customer_id).first()
        if customer:
            details_table_data.append(['Customer:', customer.customer_name])
    
    details_table = Table(details_table_data, colWidths=[2*inch, 3*inch])
    details_table.setStyle(TableStyle([
        ('FONTNAME', (0, 0), (-1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 0), (-1, -1), 9),
        ('BACKGROUND', (0, 0), (0, -1), colors.HexColor('#F8F9FA')),
        ('TEXTCOLOR', (0, 0), (-1, -1), colors.black),
        ('ALIGN', (0, 0), (0, -1), 'LEFT'),
        ('ALIGN', (1, 0), (1, -1), 'LEFT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BOX', (0, 0), (-1, -1), 0.5, colors.black),
        ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.black),
    ]))
    
    elements.append(details_table)
    elements.append(Spacer(1, 20))
    
    # Collect data based on filters
    all_data = []
    total_amount = 0
    
    # Sales Invoice Payments
    if receipt_type in ['all', 'sales']:
        sales_payments = SalesInvoicePaid.objects.filter(
            sales_payment_date__range=[start_date, end_date]
        ).select_related('sales_ip_invoice_no__customerid')
        
        if customer_id:
            sales_payments = sales_payments.filter(sales_ip_invoice_no__customerid_id=customer_id)
        
        for payment in sales_payments:
            all_data.append({
                'date': payment.sales_payment_date.date(),
                'type': 'Sales Receipt',
                'reference': f"SI#{payment.sales_ip_invoice_no.sales_invoice_no}",
                'customer': payment.sales_ip_invoice_no.customerid.customer_name,
                'amount': payment.sales_payment_amount,
                'mode': payment.sales_payment_mode,
                'ref_no': payment.sales_payment_ref_no
            })
            total_amount += payment.sales_payment_amount
    
    # Other Receipts
    if receipt_type in ['all', 'other']:
        other_receipts = SalesInvoicePaid.objects.all()
        
        if customer_id:
            other_receipts = other_receipts.filter(customer_id=customer_id)
        
        for receipt in other_receipts:
            party_name = receipt.customer.customer_name if receipt.customer else 'General Receipt'
            reference = f"RCPT#{receipt.receipt_id}"
            if receipt.sales_invoice:
                reference = f"SI#{receipt.sales_invoice.sales_invoice_no}"
            
            all_data.append({
                'date': receipt.receipt_date,
                'type': 'Other Receipt',
                'reference': reference,
                'customer': party_name,
                'amount': receipt.receipt_amount,
                'mode': receipt.receipt_method,
                'ref_no': receipt.receipt_reference or 'N/A'
            })
            total_amount += receipt.receipt_amount
    
    # Sort data by date
    all_data.sort(key=lambda x: x['date'], reverse=True)
    
    # Create table data
    table_data = [['Date', 'Type', 'Reference', 'Customer', 'Amount (₹)', 'Mode', 'Ref No.']]
    
    # Add data rows
    for item in all_data:
        row = [
            item['date'].strftime('%d-%m-%Y'),
            item['type'],
            item['reference'],
            Paragraph(item['customer'], styles['Normal']),
            f"₹{item['amount']:,.2f}",
            item['mode'],
            item['ref_no']
        ]
        table_data.append(row)
    
    # Create table
    if len(table_data) > 1:
        table = Table(table_data, repeatRows=1, colWidths=[0.8*inch, 1*inch, 1*inch, 1.5*inch, 0.8*inch, 0.8*inch, 1*inch])
        table.setStyle(TableStyle([
            # Header style
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2E86AB')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 8),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 8),
            
            # Data rows
            ('BACKGROUND', (0, 1), (-1, -1), colors.white),
            ('TEXTCOLOR', (0, 1), (-1, -1), colors.black),
            ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
            ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
            ('FONTSIZE', (0, 1), (-1, -1), 7),
            ('TOPPADDING', (0, 1), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 1), (-1, -1), 4),
            
            # Grid
            ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#DDDDDD')),
            ('LINEBELOW', (0, 0), (-1, 0), 1, colors.black),
            
            # Column alignment
            ('ALIGN', (4, 1), (4, -1), 'RIGHT'),  # Amount right aligned
        ]))
        elements.append(table)
        
        # Add total row
        elements.append(Spacer(1, 10))
        total_table_data = [
            ['', '', '', 'TOTAL:', f"₹{total_amount:,.2f}", '', '']
        ]
        total_table = Table(total_table_data, colWidths=[0.8*inch, 1*inch, 1*inch, 1.5*inch, 0.8*inch, 0.8*inch, 1*inch])
        total_table.setStyle(TableStyle([
            ('BACKGROUND', (3, 0), (4, 0), colors.HexColor('#F8F9FA')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.black),
            ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
            ('FONTNAME', (3, 0), (4, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 8),
            ('ALIGN', (4, 0), (4, 0), 'RIGHT'),
            ('BOX', (0, 0), (-1, 0), 0.5, colors.black),
        ]))
        elements.append(total_table)
    else:
        no_data = Paragraph("<b>No receipts found for the selected criteria.</b>", styles['Normal'])
        elements.append(no_data)
    
    # Summary section
    elements.append(Spacer(1, 20))
    summary_data = [
        ['Summary', ''],
        ['Total Receipts:', f"{len(all_data)}"],
        ['Total Amount:', f"₹{total_amount:,.2f}"],
        ['Average per Receipt:', f"₹{total_amount/len(all_data):,.2f}" if all_data else '₹0.00'],
    ]
    
    summary_table = Table(summary_data, colWidths=[2*inch, 2*inch])
    summary_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2E86AB')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 9),
        ('BACKGROUND', (0, 1), (-1, -1), colors.HexColor('#F8F9FA')),
        ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 1), (-1, -1), 8),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.black),
    ]))
    elements.append(summary_table)
    
    # Footer for print
    elements.append(Spacer(1, 20))
    footer_text = f"Generated by Pharmacy Management System on {timezone.now().strftime('%d-%m-%Y %H:%M')} - Page 1"
    footer = Paragraph(footer_text, ParagraphStyle(
        'Footer',
        parent=styles['Normal'],
        fontSize=7,
        alignment=1,
        textColor=colors.HexColor('#666666'),
    ))
    elements.append(footer)
    
    # Generate PDF
    doc.build(elements)
    pdf = buffer.getvalue()
    buffer.close()
    response.write(pdf)
    
    return response

def export_receipts_excel(request):
    """
    Export receipts data to Excel
    """
    # Get filter parameters from request
    receipt_type = request.GET.get('receipt_type', 'all')
    start_date_str = request.GET.get('start_date')
    end_date_str = request.GET.get('end_date')
    customer_id = request.GET.get('customer')
    
    # Set default date range if not provided (last 30 days)
    if not start_date_str:
        start_date = timezone.now().date() - timedelta(days=30)
    else:
        start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
    
    if not end_date_str:
        end_date = timezone.now().date()
    else:
        end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
    
    # Collect data based on filters
    all_data = []
    total_amount = 0
    
    # Sales Invoice Payments
    if receipt_type in ['all', 'sales']:
        sales_payments = SalesInvoicePaid.objects.filter(
            sales_payment_date__range=[start_date, end_date]
        ).select_related('sales_ip_invoice_no__customerid')
        
        if customer_id:
            sales_payments = sales_payments.filter(sales_ip_invoice_no__customerid_id=customer_id)
        
        for payment in sales_payments:
            all_data.append({
                'Date': payment.sales_payment_date.date(),
                'Type': 'Sales Receipt',
                'Reference': f"SI#{payment.sales_ip_invoice_no.sales_invoice_no}",
                'Customer': payment.sales_ip_invoice_no.customerid.customer_name,
                'Amount': payment.sales_payment_amount,
                'Payment Mode': payment.sales_payment_mode,
                'Reference No': payment.sales_payment_ref_no,
                'Status': 'Completed'
            })
            total_amount += payment.sales_payment_amount
    
    # Other Receipts
    if receipt_type in ['all', 'other']:
        other_receipts = SalesInvoicePaid.objects.all()
        
        if customer_id:
            other_receipts = other_receipts.filter(customer_id=customer_id)
        
        for receipt in other_receipts:
            party_name = receipt.customer.customer_name if receipt.customer else 'General Receipt'
            reference = f"RCPT#{receipt.receipt_id}"
            if receipt.sales_invoice:
                reference = f"SI#{receipt.sales_invoice.sales_invoice_no}"
            
            all_data.append({
                'Date': receipt.receipt_date,
                'Type': 'Other Receipt',
                'Reference': reference,
                'Customer': party_name,
                'Amount': receipt.receipt_amount,
                'Payment Mode': receipt.receipt_method,
                'Reference No': receipt.receipt_reference or 'N/A',
                'Status': 'Completed'
            })
            total_amount += receipt.receipt_amount
    
    # Sort data by date
    all_data.sort(key=lambda x: x['Date'], reverse=True)
    
    # Create DataFrame
    if all_data:
        df = pd.DataFrame(all_data)
        
        # Format date column
        df['Date'] = pd.to_datetime(df['Date']).dt.strftime('%d-%m-%Y')
        
        # Format amount column with Indian currency format
        df['Amount'] = df['Amount'].apply(lambda x: f"₹{x:,.2f}")
        
        # Reorder columns for better presentation
        column_order = ['Date', 'Type', 'Reference', 'Customer', 'Amount', 'Payment Mode', 'Reference No', 'Status']
        df = df[column_order]
    else:
        # Create empty DataFrame with columns if no data
        df = pd.DataFrame(columns=['Date', 'Type', 'Reference', 'Customer', 'Amount', 'Payment Mode', 'Reference No', 'Status'])
    
    # Create response object
    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    filename = f"receipts_report_{timezone.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    
    # Create Excel file using pandas
    with pd.ExcelWriter(response, engine='openpyxl') as writer:
        # Write main data
        df.to_excel(writer, sheet_name='Receipts', index=False, startrow=5)
        
        # Get workbook and worksheet
        workbook = writer.book
        worksheet = writer.sheets['Receipts']
        
        # Add title and header information
        title = "PHARMACY MANAGEMENT SYSTEM - RECEIPTS REPORT"
        if receipt_type != 'all':
            title += f" - {receipt_type.upper()} RECEIPTS"
        
        # Title
        worksheet['A1'] = title
        worksheet['A2'] = f"Report Period: {start_date} to {end_date}"
        worksheet['A3'] = f"Generated On: {timezone.now().strftime('%d-%m-%Y %H:%M')}"
        
        if customer_id:
            customer = CustomerMaster.objects.filter(customerid=customer_id).first()
            if customer:
                worksheet['A4'] = f"Customer: {customer.customer_name}"
        
        # Style the header
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        
        # Title styling
        title_cell = worksheet['A1']
        title_cell.font = Font(size=16, bold=True, color='2E86AB')
        title_cell.alignment = Alignment(horizontal='center')
        
        # Header information styling
        for row in [2, 3, 4]:
            cell = worksheet[f'A{row}']
            cell.font = Font(size=11, bold=True)
        
        # Merge title across columns
        worksheet.merge_cells('A1:H1')
        
        # Header styling
        for col in range(1, len(column_order) + 1):
            cell = worksheet.cell(row=6, column=col)
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill(start_color="2E86AB", end_color="2E86AB", fill_type="solid")
            cell.alignment = Alignment(horizontal='center', vertical='center')
            cell.border = Border(
                left=Side(style='thin'),
                right=Side(style='thin'),
                top=Side(style='thin'),
                bottom=Side(style='thin')
            )
        
        # Adjust column widths
        column_widths = {
            'A': 12,  # Date
            'B': 15,  # Type
            'C': 18,  # Reference
            'D': 30,  # Customer
            'E': 15,  # Amount
            'F': 15,  # Payment Mode
            'G': 20,  # Reference No
            'H': 12   # Status
        }
        
        for col_letter, width in column_widths.items():
            worksheet.column_dimensions[col_letter].width = width
        
        # Add summary section
        if all_data:
            summary_row = len(all_data) + 8
            worksheet[f'D{summary_row}'] = 'SUMMARY'
            worksheet[f'D{summary_row}'].font = Font(bold=True, size=12)
            
            worksheet[f'D{summary_row + 1}'] = 'Total Receipts:'
            worksheet[f'E{summary_row + 1}'] = len(all_data)
            
            worksheet[f'D{summary_row + 2}'] = 'Total Amount:'
            worksheet[f'E{summary_row + 2}'] = f"₹{total_amount:,.2f}"
            worksheet[f'E{summary_row + 2}'].font = Font(bold=True)
            
            worksheet[f'D{summary_row + 3}'] = 'Average per Receipt:'
            worksheet[f'E{summary_row + 3}'] = f"₹{total_amount/len(all_data):,.2f}" if all_data else '₹0.00'
            
            # Style summary section
            for row in range(summary_row, summary_row + 4):
                worksheet[f'D{row}'].font = Font(bold=True)
                worksheet[f'D{row}'].fill = PatternFill(start_color="F8F9FA", end_color="F8F9FA", fill_type="solid")
    
    return response


    from django.http import HttpResponse
from django.template.loader import render_to_string
from io import BytesIO
import csv
from .models import ProductMaster

# Simple CSV Export (No external packages needed)
def export_products_excel(request):
    """Export products to CSV/Excel"""
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="products_export.csv"'
    
    writer = csv.writer(response)
    # Write headers
    writer.writerow(['ID', 'Product Name', 'Company', 'Packing', 'Salt', 'Category', 'HSN Code', 'Barcode'])
    
    # Get product data
    products = ProductMaster.objects.all().order_by('productid')
    
    # Write data
    for product in products:
        writer.writerow([
            product.productid,
            product.product_name,
            product.product_company,
            product.product_packing,
            product.product_salt,
            product.product_category,
            product.product_hsn,
            product.product_barcode or 'N/A'
        ])
    
    return response

# PDF Export (If you have reportlab installed)
def export_products_pdf(request):
    """Export products to PDF"""
    try:
        from reportlab.pdfgen import canvas
        from reportlab.lib.pagesizes import A4
        
        response = HttpResponse(content_type='application/pdf')
        response['Content-Disposition'] = 'attachment; filename="products_report.pdf"'
        
        buffer = BytesIO()
        p = canvas.Canvas(buffer, pagesize=A4)
        
        # Add title
        p.setFont("Helvetica-Bold", 16)
        p.drawString(100, 800, "Products Report")
        
        # Add date
        p.setFont("Helvetica", 10)
        from django.utils import timezone
        p.drawString(100, 780, f"Generated on: {timezone.now().strftime('%Y-%m-%d %H:%M')}")
        
        # Get product data
        products = ProductMaster.objects.all().order_by('productid')[:50]  # Limit for one page
        
        # Add table headers
        p.setFont("Helvetica-Bold", 10)
        y_position = 750
        headers = ['ID', 'Product Name', 'Company', 'Packing']
        
        for i, header in enumerate(headers):
            p.drawString(100 + (i * 120), y_position, header)
        
        y_position -= 20
        
        # Add product data
        p.setFont("Helvetica", 8)
        for product in products:
            if y_position < 100:  # Start new page if needed
                p.showPage()
                p.setFont("Helvetica", 8)
                y_position = 750
            
            p.drawString(100, y_position, str(product.productid))
            p.drawString(150, y_position, product.product_name[:20])  # Limit name length
            p.drawString(300, y_position, product.product_company[:15])  # Limit company length
            p.drawString(450, y_position, product.product_packing)
            y_position -= 15
        
        p.save()
        buffer.seek(0)
        response.write(buffer.getvalue())
        buffer.close()
        return response
        
    except ImportError:
        # Fallback to HTML if reportlab is not installed
        return export_products_html(request)

# HTML Export Fallback
def export_products_html(request):
    """Export products as HTML (can be printed as PDF)"""
    products = ProductMaster.objects.all().order_by('productid')
    
    html_content = render_to_string('products_export.html', {
        'products': products,
        'title': 'Products Report'
    })
    
    response = HttpResponse(html_content, content_type='text/html')
    response['Content-Disposition'] = 'attachment; filename="products_report.html"'
    return response


@login_required
def inventory_search_suggestions(request):
    query = request.GET.get('q', '').strip()
    if len(query) < 2:
        return JsonResponse({'suggestions': [], 'products': []})
    
    products = list(ProductMaster.objects.filter(
        Q(product_name__icontains=query) |
        Q(product_company__icontains=query) |
        Q(product_salt__icontains=query)
    ).values('product_name', 'product_company', 'product_packing').order_by(
        'product_name', 'product_company'
    )[:10])
    
    suggestions = [f"{product['product_name']} - {product['product_company']}" for product in products]
    return JsonResponse({'suggestions': suggestions, 'products': products})


@login_required
def delete_invoice_series(request, series_id):
    """Delete invoice series"""
    if request.method == 'POST':
        try:
            series = InvoiceSeries.objects.get(series_id=series_id)
            series_name = series.series_name
            series.delete()
            return JsonResponse({'success': True, 'message': f'Series "{series_name}" deleted successfully'})
        except InvoiceSeries.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Series not found'})
        except Exception as e:
            return JsonResponse({'success': False, 'error': str(e)})
    return JsonResponse({'success': False, 'error': 'Invalid request method'})

@login_required
def get_suppliers_api(request):
    """API endpoint to get all suppliers for the payment form dialog"""
    try:
        suppliers = SupplierMaster.objects.all().order_by('supplier_name')
        suppliers_data = []
        
        for supplier in suppliers:
            suppliers_data.append({
                'supplierid': supplier.supplierid,
                'supplier_name': supplier.supplier_name,
                'supplier_mobile': supplier.supplier_mobile,
                'supplier_address': supplier.supplier_address,
                'supplier_emailid': supplier.supplier_emailid
            })
        
        return JsonResponse(suppliers_data, safe=False)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)
@login_required
def get_suppliers_with_invoices(request):
    """Get suppliers with their pending invoices for payment form"""
    from core.models import SupplierMaster, InvoiceMaster
    
    try:
        suppliers = SupplierMaster.objects.all().order_by('supplier_name')
        result = []
        
        for supplier in suppliers:
            invoices = InvoiceMaster.objects.filter(
                supplierid=supplier
            ).prefetch_related('applied_return_credits').order_by('-invoice_date')
            
            invoice_list = []
            for invoice in invoices:
                balance_due = invoice.balance_due
                if balance_due > 0:
                    invoice_list.append({
                        'invoice_id': invoice.invoiceid,
                        'invoice_no': invoice.invoice_no,
                        'balance_due': float(balance_due)
                    })
            
            result.append({
                'supplierid': supplier.supplierid,
                'supplier_name': supplier.supplier_name,
                'supplier_mobile': supplier.supplier_mobile,
                'supplier_address': supplier.supplier_address,
                'invoices': invoice_list
            })
        
        return JsonResponse(result, safe=False)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)

@login_required
def payment_list(request):
    payments = InvoicePaid.objects.select_related('ip_invoiceid__supplierid').all().order_by('-payment_date')
    
    # Search functionality
    search_query = request.GET.get('search', '')
    if search_query:
        payments = payments.filter(
            Q(ip_invoiceid__invoice_no__icontains=search_query) |
            Q(ip_invoiceid__supplierid__supplier_name__icontains=search_query) |
            Q(payment_ref_no__icontains=search_query) |
            Q(payment_mode__icontains=search_query)
        )
    
    # Filter by date range
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    if start_date and end_date:
        try:
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date, '%Y-%m-%d').date()
            payments = payments.filter(payment_date__range=[start_date, end_date])
        except ValueError:
            messages.error(request, "Invalid date format. Please use YYYY-MM-DD.")
    
    # Calculate total amount
    total_amount = payments.aggregate(Sum('payment_amount'))['payment_amount__sum'] or 0
    
    # Add payment status and balance information to each payment
    for payment in payments:
        invoice = payment.ip_invoiceid
        balance = invoice.balance_due
        
        if balance <= 0.01:
            payment.current_status = 'Paid'
        elif invoice.invoice_paid > 0:
            payment.current_status = 'Partial'
        else:
            payment.current_status = 'Unpaid'
        
        payment.current_balance = balance
    
    # Pagination
    paginator = Paginator(payments, 15)
    page_number = request.GET.get('page')
    payments = paginator.get_page(page_number)
    
    context = {
        'payments': payments,
        'search_query': search_query,
        'start_date': start_date if 'start_date' in locals() else '',
        'end_date': end_date if 'end_date' in locals() else '',
        'total_amount': total_amount,
        'title': 'Payment List'
    }
    return render(request, 'finance/payment_list.html', context)

@login_required
def edit_payment(request, pk):
    payment = get_object_or_404(InvoicePaid, pk=pk)
    original_amount = payment.payment_amount
    
    if request.method == 'POST':
        form = PaymentForm(request.POST, instance=payment)
        if form.is_valid():
            with transaction.atomic():
                new_payment = form.save(commit=False)
                difference = new_payment.payment_amount - original_amount
                
                # Check if new amount would exceed the invoice total
                invoice = payment.ip_invoiceid
                if new_payment.payment_amount > invoice.balance_due + original_amount:
                    messages.error(request, "Payment amount cannot exceed the invoice balance after return-credit adjustments.")
                    return redirect('edit_payment', pk=pk)
                
                # Update payment
                new_payment.save()
                
                # Update invoice paid amount
                invoice.refresh_from_db()
                new_balance = invoice.balance_due
                if new_balance <= 0.01:
                    invoice.payment_status = 'paid'
                elif invoice.invoice_paid > 0 or invoice.return_credit_adjusted > 0:
                    invoice.payment_status = 'partial'
                else:
                    invoice.payment_status = 'unpaid'
                
                invoice.save(update_fields=['payment_status'])
                
                # Log the update
                print(f"Payment updated: Invoice #{invoice.invoice_no}, Amount change: ₹{difference}, New Balance: ₹{new_balance}")
            
            messages.success(request, f"Payment updated successfully! Invoice balance updated.")
            return redirect('payment_list')
    else:
        form = PaymentForm(instance=payment)
    
    context = {
        'form': form,
        'payment': payment,
        'title': 'Edit Payment'
    }
    return render(request, 'finance/payment_form.html', context)

@login_required
def delete_payment(request, pk):
    payment = get_object_or_404(InvoicePaid, pk=pk)
    
    if request.method == 'POST':
        with transaction.atomic():
            # Store invoice and payment amount before deletion
            invoice = payment.ip_invoiceid
            payment_amount = payment.payment_amount
            
            # Delete payment first
            payment.delete()
            
            # Recalculate invoice_paid from remaining payments
            from django.db.models import Sum
            remaining_payments = InvoicePaid.objects.filter(ip_invoiceid=invoice)
            total_paid = remaining_payments.aggregate(Sum('payment_amount'))['payment_amount__sum'] or 0
            invoice.invoice_paid = total_paid
            
            # Update payment status
            new_balance = invoice.balance_due
            if new_balance <= 0.01:
                invoice.payment_status = 'paid'
            elif invoice.invoice_paid > 0:
                invoice.payment_status = 'partial'
            else:
                invoice.payment_status = 'pending'
            
            invoice.save()
            
            # Log the deletion
            print(f"Payment deleted: Invoice #{invoice.invoice_no}, Amount: ₹{payment_amount}, New Balance: ₹{new_balance}")
        
        messages.success(request, "Payment deleted successfully! Invoice balance updated.")
        return redirect('payment_list')
    
    context = {
        'payment': payment,
        'title': 'Delete Payment'
    }
    return render(request, 'finance/payment_confirm_delete.html', context)

@login_required
def search_supplier_invoices(request):
    query = request.GET.get('q', '').strip()
    results = []
    
    if len(query) >= 2:
        # Search suppliers and their invoices
        suppliers = SupplierMaster.objects.filter(
            supplier_name__icontains=query
        )[:10]
        
        for supplier in suppliers:
            # Get unpaid or partially paid invoices for this supplier
            invoices = InvoiceMaster.objects.filter(
                supplierid=supplier
            ).prefetch_related('applied_return_credits').order_by('-invoice_date')
            
            supplier_results = []
            for invoice in invoices:
                balance = invoice.balance_due
                if balance > 0:  # Only show invoices with outstanding balance
                    # Determine payment status
                    if invoice.invoice_paid == 0:
                        status = 'Unpaid'
                    elif balance <= 0.01:
                        status = 'Paid'
                    else:
                        status = 'Partial'
                    
                    supplier_results.append({
                        'id': invoice.invoiceid,
                        'supplier_name': supplier.supplier_name,
                        'invoice_no': invoice.invoice_no,
                        'invoice_date': invoice.invoice_date.strftime('%d-%m-%Y'),
                        'total_amount': float(invoice.invoice_total),
                        'paid_amount': float(invoice.invoice_paid),
                        'balance_amount': float(balance),
                        'payment_status': status,
                        'text': f"{supplier.supplier_name} - Invoice #{invoice.invoice_no} (₹{balance:.2f} due)"
                    })
            results.extend(supplier_results[:5])
    
    return JsonResponse(results, safe=False)

@login_required
def export_payments_pdf(request):
    """Export payments to PDF"""
    from django.template.loader import render_to_string
    
    # Get filtered payments
    payments = InvoicePaid.objects.select_related('ip_invoiceid__supplierid').all().order_by('-payment_date')
    
    # Apply filters
    search_query = request.GET.get('search', '')
    if search_query:
        payments = payments.filter(
            Q(ip_invoiceid__invoice_no__icontains=search_query) |
            Q(ip_invoiceid__supplierid__supplier_name__icontains=search_query) |
            Q(payment_ref_no__icontains=search_query)
        )
    
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    if start_date and end_date:
        try:
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date, '%Y-%m-%d').date()
            payments = payments.filter(payment_date__range=[start_date, end_date])
        except ValueError:
            pass
    
    total_amount = payments.aggregate(Sum('payment_amount'))['payment_amount__sum'] or 0
    
    html_content = render_to_string('finance/payments_export_pdf.html', {
        'payments': payments,
        'total_amount': total_amount,
        'title': 'Payments Report',
        'start_date': start_date if 'start_date' in locals() else None,
        'end_date': end_date if 'end_date' in locals() else None,
    })
    
    response = HttpResponse(html_content, content_type='text/html')
    response['Content-Disposition'] = 'attachment; filename="payments_report.html"'
    return response

@login_required
def export_payments_excel(request):
    """Export payments to Excel"""
    import csv
    
    # Get filtered payments
    payments = InvoicePaid.objects.select_related('ip_invoiceid__supplierid').all().order_by('-payment_date')
    
    # Apply filters
    search_query = request.GET.get('search', '')
    if search_query:
        payments = payments.filter(
            Q(ip_invoiceid__invoice_no__icontains=search_query) |
            Q(ip_invoiceid__supplierid__supplier_name__icontains=search_query) |
            Q(payment_ref_no__icontains=search_query)
        )
    
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    if start_date and end_date:
        try:
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date, '%Y-%m-%d').date()
            payments = payments.filter(payment_date__range=[start_date, end_date])
        except ValueError:
            pass
    
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="payments_export.csv"'
    
    writer = csv.writer(response)
    writer.writerow(['Date', 'Amount', 'Mode', 'Supplier', 'Invoice No', 'Reference', 'Balance'])
    
    for payment in payments:
        invoice = payment.ip_invoiceid
        balance = invoice.balance_due
        writer.writerow([
            payment.payment_date.strftime('%d-%m-%Y'),
            payment.payment_amount,
            payment.payment_mode,
            invoice.supplierid.supplier_name,
            invoice.invoice_no,
            payment.payment_ref_no or '',
            balance
        ])
    
    return response

@login_required
def receipt_list(request):
    receipts = SalesInvoicePaid.objects.all().order_by('-receipt_date')
    
    # Search functionality
    search_query = request.GET.get('search', '')
    if search_query:
        receipts = receipts.filter(
            Q(customer__customer_name__icontains=search_query) |
            Q(receipt_reference__icontains=search_query) |
            Q(receipt_method__icontains=search_query)
        )
    
    # Filter by date range
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    if start_date and end_date:
        try:
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date, '%Y-%m-%d').date()
            receipts = receipts.filter(receipt_date__range=[start_date, end_date])
        except ValueError:
            messages.error(request, "Invalid date format. Please use YYYY-MM-DD.")
    
    # Calculate total amount
    total_amount = receipts.aggregate(Sum('receipt_amount'))['receipt_amount__sum'] or 0
    
    # Pagination
    paginator = Paginator(receipts, 15)
    page_number = request.GET.get('page')
    receipts = paginator.get_page(page_number)
    
    context = {
        'receipts': receipts,
        'search_query': search_query,
        'start_date': start_date if 'start_date' in locals() else '',
        'end_date': end_date if 'end_date' in locals() else '',
        'total_amount': total_amount,
        'title': 'Receipt List'
    }
    return render(request, 'finance/receipt_list.html', context)

@login_required
@login_required
def edit_receipt(request, pk):
    receipt = get_object_or_404(receipt_id=pk)
    
    if request.method == 'POST':
        form = ReceiptForm(request.POST, instance=receipt)
        if form.is_valid():
            form.save()
            messages.success(request, "Receipt updated successfully!")
            return redirect('receipt_list')
    else:
        form = ReceiptForm(instance=receipt)
    
    context = {
        'form': form,
        'receipt': receipt,
        'title': 'Edit Receipt'
    }
    return render(request, 'finance/receipt_form.html', context)

@login_required
def delete_receipt(request, pk):
    receipt = get_object_or_404(receipt_id=pk)
    
    if request.method == 'POST':
        receipt.delete()
        messages.success(request, "Receipt deleted successfully!")
        return redirect('receipt_list')
    
    context = {
        'receipt': receipt,
        'title': 'Delete Receipt'
    }
    return render(request, 'finance/receipt_confirm_delete.html', context)

@login_required
def export_receipts_pdf(request):
    """Export receipts to PDF"""
    from django.template.loader import render_to_string
    
    receipts = SalesInvoicePaid.objects.all().order_by('-receipt_date')
    total_amount = receipts.aggregate(Sum('receipt_amount'))['receipt_amount__sum'] or 0
    
    html_content = render_to_string('finance/receipts_export_pdf.html', {
        'receipts': receipts,
        'total_amount': total_amount,
        'title': 'Receipts Report'
    })
    
    response = HttpResponse(html_content, content_type='text/html')
    response['Content-Disposition'] = 'attachment; filename="receipts_report.html"'
    return response

@login_required
def export_receipts_excel(request):
    """Export receipts to Excel"""
    import csv
    
    receipts = SalesInvoicePaid.objects.all().order_by('-receipt_date')
    
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="receipts_export.csv"'
    
    writer = csv.writer(response)
    writer.writerow(['Date', 'Amount', 'Method', 'Customer', 'Reference', 'Description'])
    
    for receipt in receipts:
        writer.writerow([
            receipt.receipt_date.strftime('%d-%m-%Y'),
            receipt.receipt_amount,
            receipt.receipt_method,
            receipt.customer.customer_name if receipt.customer else '',
            receipt.receipt_reference or '',
            receipt.receipt_description or ''
        ])
    
    return response


# GST Purchase Invoice
@login_required
def print_gst_purchase_invoice(request, invoice_id):
    """Print GST-compliant purchase invoice"""
    from collections import defaultdict
    from decimal import Decimal
    
    invoice = get_object_or_404(InvoiceMaster, invoiceid=invoice_id)
    purchases = PurchaseMaster.objects.filter(product_invoiceid=invoice_id).order_by('productid')
    pharmacy = Pharmacy_Details.objects.first()
    
    # Calculate GST summary
    gst_summary = defaultdict(lambda: {'taxable_amount': Decimal('0'), 'cgst_amount': Decimal('0'), 'sgst_amount': Decimal('0'), 'total_amount': Decimal('0')})
    items_with_calculations = []
    sr_no = 1
    
    for purchase in purchases:
        base_amount = Decimal(str(purchase.product_purchase_rate)) * Decimal(str(purchase.product_quantity))
        
        if purchase.purchase_calculation_mode == 'flat':
            taxable_amount = base_amount - Decimal(str(purchase.product_discount_got))
        else:
            taxable_amount = base_amount * (Decimal('1') - (Decimal(str(purchase.product_discount_got)) / Decimal('100')))
        
        cgst_rate = Decimal(str(purchase.CGST))
        sgst_rate = Decimal(str(purchase.SGST))
        cgst_amount = taxable_amount * (cgst_rate / Decimal('100'))
        sgst_amount = taxable_amount * (sgst_rate / Decimal('100'))
        total_amount = taxable_amount + cgst_amount + sgst_amount
        
        items_with_calculations.append({
            'sr_no': sr_no,
            'purchase': purchase,
            'taxable_amount': taxable_amount,
            'cgst_amount': cgst_amount,
            'sgst_amount': sgst_amount,
            'total_amount': total_amount,
            'gst_rate': cgst_rate + sgst_rate
        })
        
        total_gst_rate = float(cgst_rate + sgst_rate)
        gst_key = str(int(round(total_gst_rate)))
        gst_summary[gst_key]['taxable_amount'] += taxable_amount
        gst_summary[gst_key]['cgst_amount'] += cgst_amount
        gst_summary[gst_key]['sgst_amount'] += sgst_amount
        gst_summary[gst_key]['total_amount'] += total_amount
        sr_no += 1
    
    total_taxable = sum(item['taxable_amount'] for item in items_with_calculations)
    total_cgst = sum(item['cgst_amount'] for item in items_with_calculations)
    total_sgst = sum(item['sgst_amount'] for item in items_with_calculations)
    grand_total = total_taxable + total_cgst + total_sgst + Decimal(str(invoice.transport_charges or 0))
    
    # Convert to words
    def number_to_words(n):
        if n == 0: return "Zero Rupees Only"
        ones = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine"]
        tens = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]
        teens = ["Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen", "Eighteen", "Nineteen"]
        
        def convert_below_thousand(num):
            if num == 0: return ""
            elif num < 10: return ones[num]
            elif num < 20: return teens[num - 10]
            elif num < 100: return tens[num // 10] + (" " + ones[num % 10] if num % 10 != 0 else "")
            else: return ones[num // 100] + " Hundred" + (" " + convert_below_thousand(num % 100) if num % 100 != 0 else "")
        
        crore = int(n // 10000000)
        n %= 10000000
        lakh = int(n // 100000)
        n %= 100000
        thousand = int(n // 1000)
        n %= 1000
        hundred = int(n)
        
        result = []
        if crore > 0: result.append(convert_below_thousand(crore) + " Crore")
        if lakh > 0: result.append(convert_below_thousand(lakh) + " Lakh")
        if thousand > 0: result.append(convert_below_thousand(thousand) + " Thousand")
        if hundred > 0: result.append(convert_below_thousand(hundred))
        
        return " ".join(result) + " Rupees Only"
    
    amount_in_words = number_to_words(float(grand_total))
    
    gst_5 = gst_summary.get('5', {'taxable_amount': Decimal('0'), 'cgst_amount': Decimal('0'), 'sgst_amount': Decimal('0'), 'total_amount': Decimal('0')})
    gst_12 = gst_summary.get('12', {'taxable_amount': Decimal('0'), 'cgst_amount': Decimal('0'), 'sgst_amount': Decimal('0'), 'total_amount': Decimal('0')})
    gst_18 = gst_summary.get('18', {'taxable_amount': Decimal('0'), 'cgst_amount': Decimal('0'), 'sgst_amount': Decimal('0'), 'total_amount': Decimal('0')})
    
    context = {
        'invoice': invoice,
        'items': items_with_calculations,
        'gst_summary': dict(gst_summary),
        'gst_5': gst_5,
        'gst_12': gst_12,
        'gst_18': gst_18,
        'total_taxable': total_taxable,
        'total_cgst': total_cgst,
        'total_sgst': total_sgst,
        'grand_total': grand_total,
        'amount_in_words': amount_in_words,
        'pharmacy': pharmacy,
    }
    
    return render(request, 'purchases/gst_purchase_invoice.html', context)