import json
import re
from django.shortcuts import render, redirect
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import JsonResponse
from django.db import transaction
from django.db.models import Sum, Q
from django.views.decorators.http import require_GET
from .models import (
    ProductMaster, SupplierMaster, CustomerMaster, PurchaseMaster, SaleRateMaster, InvoiceMaster,
    SalesMaster, Challan1, SupplierChallanMaster, SupplierChallanMaster2,
    InvoicePaid, AdvanceLedger, SupplierAdvance, ReturnInvoiceMaster,
    PurchaseReturnInvoicePaid, ReturnCreditAdjustment,
)
from .customer_settlement import (
    customer_available_advance,
    customer_return_credit_balances,
)
from .forms import InvoiceForm
from .stock_manager import StockManager
import logging
from datetime import datetime, timedelta, date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from .roundoff_utils import apply_roundoff, calculate_roundoff
from .year_filter_utils import get_current_financial_year, is_date_in_financial_year

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Simple file logging for debugging
import os
log_file = os.path.join(os.path.dirname(__file__), 'invoice_debug.log')
file_handler = logging.FileHandler(log_file)
file_handler.setLevel(logging.INFO)
formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
file_handler.setFormatter(formatter)
logger.addHandler(file_handler)


def _normalize_purchase_expiry(value):
    expiry = str(value or '').strip()
    month = None
    year = None

    match = re.fullmatch(r'(\d{1,2})[-/](\d{2}|\d{4})', expiry)
    if match:
        month = int(match.group(1))
        year_text = match.group(2)
        year = int(f'20{year_text}') if len(year_text) == 2 else int(year_text)
    else:
        match = re.fullmatch(r'(\d{4})[-/](\d{1,2})(?:[-/]\d{1,2})?', expiry)
        if match:
            year = int(match.group(1))
            month = int(match.group(2))
        else:
            digits = re.sub(r'\D', '', expiry)
            if len(digits) == 4:
                month = int(digits[:2])
                year = int(f'20{digits[2:]}')
            elif len(digits) == 6:
                month = int(digits[:2])
                year = int(digits[2:])

    if month is None or year is None:
        raise ValueError(
            f"Invalid expiry format {expiry!r}; enter MM-YYYY (for example, 08-2026)"
        )
    if not 1 <= month <= 12:
        raise ValueError(f"Invalid expiry month in {expiry!r}; month must be between 01 and 12")

    current_year = datetime.now().year
    if year < 2000 or year > current_year + 50:
        raise ValueError(f"Invalid expiry year {year}")

    return f'{month:02d}-{year:04d}'


def _record_initial_supplier_payment(invoice, payment_mode, return_credit_adjusted=Decimal('0.00')):
    payment_mode = str(payment_mode or '').strip().lower()
    if payment_mode == 'credit':
        return Decimal('0.00'), Decimal('0.00')
    if payment_mode != 'cash':
        raise ValueError('Initial supplier payment mode must be Cash or Credit.')

    invoice_total = max(
        Decimal('0'), Decimal(str(invoice.invoice_total or 0))
    ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    credit_adjusted = min(
        invoice_total,
        max(Decimal('0'), Decimal(str(return_credit_adjusted or 0))),
    ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    amount = max(
        Decimal('0'),
        invoice_total
        - credit_adjusted
        - Decimal(str(invoice.invoice_paid or 0)),
    )
    invoice_balance = max(
        Decimal('0'),
        invoice_total - Decimal(str(invoice.invoice_paid or 0)),
    )
    applied_amount = min(amount, invoice_balance)
    excess_amount = amount - applied_amount

    if applied_amount > 0:
        InvoicePaid.objects.create(
            ip_invoiceid=invoice,
            payment_date=invoice.invoice_date,
            payment_amount=float(applied_amount),
            payment_mode='Cash',
            payment_ref_no='',
        )
    elif amount == 0:
        invoice.payment_status = 'paid'
        invoice.save(update_fields=['payment_status'])

    if excess_amount > 0:
        advance = SupplierAdvance.objects.create(
            supplier=invoice.supplierid,
            origin_invoice=invoice,
            amount=float(excess_amount),
            payment_date=invoice.invoice_date,
            payment_mode='cash',
            reference_no='',
            narration=f'Advance from payment of Invoice {invoice.invoice_no}',
        )
        AdvanceLedger.objects.create(
            party_type='supplier',
            supplier=invoice.supplierid,
            entry_type='advance_in',
            amount=float(excess_amount),
            entry_date=invoice.invoice_date,
            invoice_ref=invoice.invoice_no,
            narration=f'Advance paid with Invoice {invoice.invoice_no}',
            supplier_advance=advance,
        )

    return applied_amount, excess_amount


def _supplier_return_credit_balances(supplier, lock=False):
    """Return each purchase return's remaining refundable/adjustable credit."""
    returns = ReturnInvoiceMaster.objects.filter(
        returnsupplierid=supplier,
        credit_note_issued=True,
    ).order_by('returninvoice_date', 'returninvoiceid')
    if lock:
        returns = returns.select_for_update()
    return_invoices = list(returns)
    if not return_invoices:
        return []

    return_ids = [return_invoice.pk for return_invoice in return_invoices]
    allocated = dict(
        ReturnCreditAdjustment.objects.filter(
            return_invoice_id__in=return_ids
        ).values_list('return_invoice_id').annotate(total=Sum('amount'))
    )
    refunded = dict(
        PurchaseReturnInvoicePaid.objects.filter(
            pr_ip_returninvoiceid_id__in=return_ids
        ).values_list('pr_ip_returninvoiceid_id').annotate(total=Sum('pr_payment_amount'))
    )

    balances = []
    for return_invoice in return_invoices:
        total = Decimal(str(return_invoice.returninvoice_total or 0))
        recorded_refunds = Decimal(str(refunded.get(return_invoice.pk) or 0))
        legacy_paid = Decimal(str(return_invoice.returninvoice_paid or 0))
        already_refunded = min(total, max(recorded_refunds, legacy_paid))
        already_adjusted = Decimal(str(allocated.get(return_invoice.pk) or 0))
        available = max(Decimal('0.00'), total - already_refunded - already_adjusted)
        if available > 0:
            balances.append((return_invoice, available.quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP
            )))
    return balances


def _apply_supplier_return_credit(invoice, credit_limit, return_credit_balances=None):
    """Allocate available return credits FIFO without creating a cash payment."""
    invoice_total = max(Decimal('0'), Decimal(str(invoice.invoice_total or 0)))
    amount_to_apply = min(invoice_total, max(Decimal('0'), credit_limit))
    remaining = amount_to_apply

    if return_credit_balances is None:
        return_credit_balances = _supplier_return_credit_balances(
            invoice.supplierid, lock=True
        )
    for return_invoice, available in return_credit_balances:
        if remaining <= 0:
            break
        amount = min(available, remaining).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
        if return_invoice.returnsupplierid_id != invoice.supplierid_id:
            raise ValueError('Return credit and purchase invoice suppliers do not match.')
        adjustment = ReturnCreditAdjustment.objects.select_for_update().filter(
            purchase_invoice=invoice,
            return_invoice=return_invoice,
        ).first()
        if adjustment:
            adjustment.amount = float(
                Decimal(str(adjustment.amount)) + amount
            )
            adjustment.save(update_fields=['amount'])
        else:
            ReturnCreditAdjustment.objects.create(
                purchase_invoice=invoice,
                return_invoice=return_invoice,
                amount=float(amount),
                adjustment_date=invoice.invoice_date,
            )
        remaining -= amount

    applied = amount_to_apply - remaining
    if applied != amount_to_apply:
        raise ValueError('Available supplier return credit changed. Please reload and try again.')
    return applied


@login_required
@require_GET
def get_supplier_return_credit(request):
    supplier_id = request.GET.get('supplier_id', '').strip()
    if not supplier_id.isdigit():
        return JsonResponse({'error': 'A valid supplier is required.'}, status=400)
    try:
        supplier = SupplierMaster.objects.get(supplierid=supplier_id)
    except SupplierMaster.DoesNotExist:
        return JsonResponse({'error': 'Supplier not found.'}, status=404)

    available = sum(
        (amount for _, amount in _supplier_return_credit_balances(supplier)),
        Decimal('0.00'),
    )
    available_advance = Decimal(str(
        SupplierAdvance.objects.filter(
            supplier=supplier,
            amount__gt=0,
        ).aggregate(total=Sum('amount'))['total'] or 0
    )).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return JsonResponse({
        'available_return_credit': f'{available:.2f}',
        'available_supplier_advance': f'{Decimal(str(available_advance)):.2f}',
    })


@login_required
@require_GET
def get_customer_sales_adjustments(request):
    customer_id = request.GET.get('customer_id', '').strip()
    if not customer_id.isdigit():
        return JsonResponse({'error': 'A valid customer is required.'}, status=400)
    try:
        customer = CustomerMaster.objects.get(customerid=customer_id)
    except CustomerMaster.DoesNotExist:
        return JsonResponse({'error': 'Customer not found.'}, status=404)

    return_credit = sum(
        (amount for _, amount in customer_return_credit_balances(customer)),
        Decimal('0.00'),
    )
    advance = customer_available_advance(customer)
    return JsonResponse({
        'available_return_credit': f'{return_credit:.2f}',
        'available_customer_advance': f'{advance:.2f}',
    })


@login_required
def add_invoice_with_products(request):
    current_fy = request.session.get('selected_year', get_current_financial_year())

    if request.method == 'POST':
        try:
            # Debug: Log the POST data
            logger.info(f"POST data received: {request.POST}")
            
            # Handle form submission
            invoice_form = InvoiceForm(request.POST)
            
            # Debug: Check form validation
            if not invoice_form.is_valid():
                logger.error(f"Invoice form validation errors: {invoice_form.errors}")
                messages.error(request, f"Invoice form validation failed: {invoice_form.errors}")
                # Return to form with errors
                suppliers = SupplierMaster.objects.all().order_by('supplier_name')
                products = ProductMaster.objects.all().order_by('product_name')
                context = {
                    'invoice_form': invoice_form,
                    'suppliers': suppliers,
                    'products': products,
                    'current_fy': current_fy,
                    'title': 'Add Invoice with Products'
                }
                return render(request, 'purchases/combined_invoice_form.html', context)

            if not is_date_in_financial_year(
                invoice_form.cleaned_data['invoice_date'], current_fy
            ):
                messages.error(
                    request,
                    f'Invoice date must be within FY {current_fy}-{str(current_fy + 1)[2:]}.',
                )
                suppliers = SupplierMaster.objects.all().order_by('supplier_name')
                products = ProductMaster.objects.all().order_by('product_name')
                return render(request, 'purchases/combined_invoice_form.html', {
                    'invoice_form': invoice_form,
                    'suppliers': suppliers,
                    'products': products,
                    'current_fy': current_fy,
                    'title': 'Add Invoice with Products',
                })

            payment_mode = request.POST.get('initial_payment_mode', '').strip().lower()
            if payment_mode not in {'cash', 'credit'}:
                messages.error(request, 'Select Cash or Credit as the payment mode.')
                return redirect('add_invoice_with_products')
            apply_return_credit = request.POST.get('apply_return_credit') == 'on'
            apply_supplier_advance = request.POST.get('apply_supplier_advance') == 'on'
            
            # Process products data from JavaScript
            products_data = request.POST.get('products_data', '')
            challan_flag = request.POST.get('is_from_challan', 'false').lower()
            is_from_challan = challan_flag == 'true'
            is_mixed_mode = challan_flag == 'mixed'
            logger.info(f"Products data received: {products_data}")
            logger.info(f"Challan flag: {challan_flag}")
            
            # Allow invoice creation without products - just log it
            if not products_data or products_data.strip() == '' or products_data.strip() == '[]':
                logger.info("Invoice being created without products - header only")
                products_data = '[]'  # Set empty array for processing
            
            try:
                products = json.loads(products_data)
            except json.JSONDecodeError as e:
                logger.error(f"JSON decode error: {e}")
                messages.error(request, "Invalid products data format. Please try again.")
                suppliers = SupplierMaster.objects.all().order_by('supplier_name')
                products_list = ProductMaster.objects.all().order_by('product_name')
                context = {
                    'invoice_form': invoice_form,
                    'suppliers': suppliers,
                    'products': products_list,
                    'current_fy': current_fy,
                    'title': 'Add Invoice with Products'
                }
                return render(request, 'purchases/combined_invoice_form.html', context)

            if not isinstance(products, list) or any(not isinstance(product, dict) for product in products):
                messages.error(request, "Invalid products data. Please review the invoice products and try again.")
                suppliers = SupplierMaster.objects.all().order_by('supplier_name')
                products_list = ProductMaster.objects.all().order_by('product_name')
                return render(request, 'purchases/combined_invoice_form.html', {
                    'invoice_form': invoice_form,
                    'suppliers': suppliers,
                    'products': products_list,
                    'products_data': products_data,
                    'current_fy': current_fy,
                    'title': 'Add Invoice with Products'
                })
            
            # Ignore empty product rows while retaining selected rows for strict validation.
            valid_products = []
            for product in products:
                if product.get('productid'):
                    valid_products.append(product)
            
            # Log if no valid products but continue with invoice creation
            if not valid_products:
                logger.info("Creating invoice without valid products - header only invoice")
                valid_products = []  # Empty list for processing
            
            # Use valid products for processing
            products = valid_products
            
            # Use transaction to ensure data consistency
            with transaction.atomic():
                # Create invoice
                invoice = invoice_form.save(commit=False)
                invoice.invoice_paid = 0
                invoice.save()
                logger.info(f"Invoice created with ID: {invoice.invoiceid}")
                
                total_amount = 0
                total_cgst_amount = 0
                total_sgst_amount = 0
                products_added = 0
                errors = []
                
                for i, product_data in enumerate(products):
                    if not product_data.get('productid'):
                        continue
                    sid = transaction.savepoint()
                    try:
                        # Get product details
                        product = ProductMaster.objects.get(productid=product_data['productid'])
                        
                        # Validate required fields
                        batch_no = str(product_data.get('batch_no') or '').strip()
                        expiry = str(product_data.get('expiry') or '').strip()
                        
                        if not batch_no:
                            raise ValueError(f"Batch number is required for {product.product_name}")
                        
                        if not expiry:
                            raise ValueError(f"Expiry date is required for {product.product_name}")
                        
                        expiry = _normalize_purchase_expiry(expiry)
                        exp_month, exp_year = map(int, expiry.split('-'))
                        expiry_date = datetime(exp_year, exp_month, 1).date()
                        
                        # Convert and validate numeric fields
                        try:
                            mrp = float(str(product_data.get('mrp', 0) or 0))
                            purchase_rate = float(str(product_data.get('purchase_rate', 0) or 0))
                            quantity = float(str(product_data.get('quantity', 0) or 0))
                            free_qty = float(str(product_data.get('free_qty', 0) or 0))
                            scheme = float(str(product_data.get('scheme', 0) or 0))
                            discount = float(str(product_data.get('discount', 0) or 0))
                            cgst = float(str(product_data.get('cgst', 0) or 0))
                            sgst = float(str(product_data.get('sgst', 0) or 0))
                        except (ValueError, TypeError) as e:
                            raise ValueError(f"Invalid numeric values for {product.product_name}: {e}")
                        
                        if quantity <= 0:
                            raise ValueError(f"Quantity must be greater than 0 for {product.product_name}")
                        if purchase_rate <= 0:
                            raise ValueError(f"Purchase rate must be greater than 0 for {product.product_name}")
                        
                        # Create purchase entry
                        purchase = PurchaseMaster()
                        purchase.product_supplierid = invoice.supplierid
                        purchase.product_invoiceid = invoice
                        purchase.product_invoice_no = invoice.invoice_no
                        purchase.productid = product
                        purchase.product_name = product.product_name
                        purchase.product_company = product.product_company
                        purchase.product_packing = product.product_packing
                        purchase.product_batch_no = batch_no
                        purchase.product_expiry = expiry
                        purchase.product_MRP = mrp
                        purchase.product_purchase_rate = purchase_rate
                        purchase.product_quantity = quantity
                        purchase.product_free_qty = free_qty
                        purchase.product_scheme = scheme
                        purchase.product_discount_got = discount
                        purchase.CGST = cgst
                        purchase.SGST = sgst
                        purchase.purchase_calculation_mode = product_data.get('calculation_mode', 'flat')
                        
                        # Challan reference fields
                        challan_no = product_data.get('challan_no', '')
                        challan_date_str = product_data.get('challan_date', '')
                        logger.info(f"Challan data received: challan_no={challan_no}, challan_date={challan_date_str}")
                        
                        purchase.source_challan_no = str(challan_no).strip() if challan_no and str(challan_no).strip() else None
                        purchase.source_challan_date = None
                        if challan_date_str and str(challan_date_str).strip():
                            for fmt in ['%d-%m-%Y', '%Y-%m-%d', '%d/%m/%Y']:
                                try:
                                    purchase.source_challan_date = datetime.strptime(str(challan_date_str).strip(), fmt).date()
                                    break
                                except ValueError:
                                    continue
                        
                        # Rate fields
                        try:
                            purchase.rate_a = float(str(product_data.get('rate_a', 0) or product_data.get('rate_A', 0) or 0))
                            purchase.rate_b = float(str(product_data.get('rate_b', 0) or product_data.get('rate_B', 0) or 0))
                            purchase.rate_c = float(str(product_data.get('rate_c', 0) or product_data.get('rate_C', 0) or 0))
                        except (ValueError, TypeError):
                            purchase.rate_a = purchase.rate_b = purchase.rate_c = 0.0
                        
                        # Calculate actual rate based on discount mode
                        calc_mode = purchase.purchase_calculation_mode
                        if calc_mode == 'flat':
                            total_amount_calc = purchase_rate * quantity
                            if discount > total_amount_calc:
                                raise ValueError(f"Flat discount cannot exceed total amount for {product.product_name}")
                            purchase.actual_rate_per_qty = round(purchase_rate - (discount / quantity if quantity > 0 else 0), 2)
                        else:
                            if discount > 100.0:
                                raise ValueError(f"Percentage discount cannot exceed 100% for {product.product_name}")
                            purchase.actual_rate_per_qty = round(purchase_rate * (1 - discount / 100.0), 2)
                        
                        purchase.product_actual_rate = purchase.actual_rate_per_qty
                        base_amount = round(purchase.product_actual_rate * quantity, 2)
                        cgst_amount = round(base_amount * (cgst / 100), 2)
                        sgst_amount = round(base_amount * (sgst / 100), 2)
                        purchase.total_amount = round(base_amount + cgst_amount + sgst_amount, 2)
                        purchase.product_transportation_charges = 0
                        
                        total_amount += purchase.total_amount
                        total_cgst_amount += cgst_amount
                        total_sgst_amount += sgst_amount
                        logger.info(f"Product {product.product_name}: Base={base_amount}, CGST={cgst_amount}, SGST={sgst_amount}, Total={purchase.total_amount}")
                        purchase.save()
                        products_added += 1
                        logger.info(f"PURCHASE CREATED: {product.product_name}, Batch: {batch_no}, Qty: {quantity}, Free Qty: {free_qty}")
                        
                        # Save sale rates if provided
                        rate_A = product_data.get('rate_a') or product_data.get('rate_A')
                        rate_B = product_data.get('rate_b') or product_data.get('rate_B')
                        rate_C = product_data.get('rate_c') or product_data.get('rate_C')
                        if rate_A or rate_B or rate_C:
                            try:
                                SaleRateMaster.objects.update_or_create(
                                    productid=product,
                                    product_batch_no=batch_no,
                                    defaults={
                                        'rate_A': float(str(rate_A)) if rate_A else 0,
                                        'rate_B': float(str(rate_B)) if rate_B else 0,
                                        'rate_C': float(str(rate_C)) if rate_C else 0
                                    }
                                )
                            except (ValueError, TypeError):
                                logger.warning(f"Invalid sale rates for {product.product_name}, skipping rate setup")
                        
                        transaction.savepoint_commit(sid)
                    except ProductMaster.DoesNotExist:
                        transaction.savepoint_rollback(sid)
                        errors.append(f"Row {i+1}: Product with ID {product_data['productid']} not found")
                    except Exception as e:
                        import traceback
                        transaction.savepoint_rollback(sid)
                        errors.append(f"Row {i+1}: {str(e)}")
                        logger.error(f"Error processing product {i+1}: {traceback.format_exc()}")

                if errors:
                    raise ValueError(
                        "Invoice was not saved because one or more products are invalid: "
                        + "; ".join(errors[:5])
                    )
                
                # Allow invoice creation even without products
                if products_added == 0:
                    logger.info(f"Invoice {invoice.invoice_no} created without products - header only")
                    messages.info(request, "📄 Invoice created without products. You can add products later by editing the invoice.")
                
                # Whole invoice discount - always apply if amount > 0 (mode check removed)
                discount_mode = request.POST.get('discount_mode_value', request.POST.get('discount_mode', 'product_wise'))
                whole_discount = 0.0
                try:
                    whole_discount = float(request.POST.get('whole_discount_amount', '0') or '0')
                except (ValueError, TypeError):
                    whole_discount = 0.0

                # Save whole_discount_amount on invoice for reference/audit
                invoice.whole_discount_amount = whole_discount
                total_tax = invoice_form.cleaned_data.get('total_tax')
                if total_tax is not None:
                    invoice.total_tax = total_tax
                    product_amount_before_tax = total_amount - total_cgst_amount - total_sgst_amount
                    invoice.invoice_total = round(
                        product_amount_before_tax
                        + total_tax
                        + float(invoice.transport_charges or 0)
                        - whole_discount,
                        2,
                    )
                invoice.save()

                # Save round-off info if fields exist
                roundoff_amount_val = request.POST.get('roundoff_amount', '0')
                roundoff_type_val = request.POST.get('roundoff_type', 'added')
                try:
                    roundoff_amount = float(str(roundoff_amount_val)) if roundoff_amount_val else 0.0
                except (ValueError, TypeError):
                    roundoff_amount = 0.0
                try:
                    invoice.roundoff_amount = roundoff_amount
                    invoice.roundoff_type = roundoff_type_val
                    invoice.save()
                except Exception:
                    invoice.save()
                
                # Move challan entries to SupplierChallanMaster2 if pulled from challan
                if is_from_challan or is_mixed_mode:
                    moved_count = 0
                    for product_data in products:
                        challan_no = product_data.get('challan_no', '')
                        if challan_no and str(challan_no).strip():
                            try:
                                # Find matching challan entries
                                challan_entries = SupplierChallanMaster.objects.filter(
                                    product_challan_no=str(challan_no).strip(),
                                    product_id=product_data.get('productid'),
                                    product_batch_no=product_data.get('batch_no', '').strip()
                                )
                                
                                for entry in challan_entries:
                                    # Copy to SupplierChallanMaster2
                                    SupplierChallanMaster2.objects.create(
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
                                    # Delete from SupplierChallanMaster
                                    entry.delete()
                                    moved_count += 1
                                    logger.info(f"Moved challan entry to SupplierChallanMaster2: {entry.product_name} - {entry.product_batch_no}")
                            except Exception as e:
                                logger.error(f"Error moving challan entry: {e}")
                    
                    if moved_count > 0:
                        logger.info(f"Total {moved_count} challan entries moved to SupplierChallanMaster2")
                
                # Non-critical errors logged only, not shown to user
                if errors:
                    for error in errors[:3]:
                        logger.warning(error)

                return_credit_applied = Decimal('0.00')
                if apply_return_credit:
                    return_credit_balances = _supplier_return_credit_balances(
                        invoice.supplierid, lock=True
                    )
                    available_return_credit = sum(
                        (amount for _, amount in return_credit_balances),
                        Decimal('0.00'),
                    )
                    if available_return_credit <= 0:
                        raise ValueError(
                            'This supplier has no unadjusted Purchase Return Debit Note.'
                        )
                    return_credit_applied = _apply_supplier_return_credit(
                        invoice,
                        available_return_credit,
                        return_credit_balances,
                    )

                advance_msg = ''
                if apply_supplier_advance:
                    available_advance = Decimal(str(
                        SupplierAdvance.objects.filter(
                            supplier=invoice.supplierid,
                            amount__gt=0,
                        ).aggregate(total=Sum('amount'))['total'] or 0
                    )).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    if available_advance <= 0:
                        raise ValueError(
                            'This supplier has no available advance to adjust.'
                        )
                    advance_limit = min(
                        Decimal(str(available_advance)),
                        max(
                            Decimal('0.00'),
                            Decimal(str(invoice.invoice_total or 0))
                            - Decimal(str(invoice.invoice_paid or 0))
                            - Decimal(str(invoice.return_credit_adjusted or 0)),
                        ),
                    )
                    if advance_limit > 0:
                        advance_msg = _auto_adjust_advance(invoice, advance_limit)

                applied_payment, excess_payment = _record_initial_supplier_payment(
                    invoice,
                    payment_mode,
                    return_credit_applied,
                )

                # Credit must remain unpaid; Cash already pays the full invoice.
                adv_msg = advance_msg

                # Success message based on whether products were added
                if products_added > 0:
                    success_msg = f"Purchase Invoice #{invoice.invoice_no} with {products_added} products added successfully!"
                else:
                    success_msg = f"Purchase Invoice #{invoice.invoice_no} created successfully (header only)!"

                if adv_msg:
                    success_msg += f" {adv_msg}"
                if applied_payment > 0:
                    success_msg += f" Rs.{applied_payment} {payment_mode} payment recorded."
                if return_credit_applied > 0:
                    success_msg += f" Rs.{return_credit_applied} Purchase Return Debit Note adjusted."
                if excess_payment > 0:
                    success_msg += f" Rs.{excess_payment} recorded as supplier advance."

                messages.success(request, success_msg)
                logger.info(f"Invoice {invoice.invoice_no} created successfully with {products_added} products")
                return redirect('invoice_detail', pk=invoice.invoiceid)
                
        except Exception as e:
            import traceback
            error_trace = traceback.format_exc()
            logger.error(f"Unexpected error creating invoice: {e}")
            logger.error(f"Full error traceback: {error_trace}")
            messages.error(request, f"Error creating invoice: {str(e)}")
            print(f"\n\n=== INVOICE CREATION ERROR ===")
            print(f"Error: {e}")
            print(f"Traceback:\n{error_trace}")
            print(f"=== END ERROR ===")
            # Return to form
            suppliers = SupplierMaster.objects.all().order_by('supplier_name')
            products = ProductMaster.objects.all().order_by('product_name')
            context = {
                'invoice_form': invoice_form,
                'suppliers': suppliers,
                'products': products,
                'products_data': products_data,
                'current_fy': current_fy,
                'title': 'Add Invoice with Products'
            }
            return render(request, 'purchases/combined_invoice_form.html', context)
    else:
        # GET request - show the form
        invoice_form = InvoiceForm()
    
    # Get suppliers and products for dropdowns
    suppliers = SupplierMaster.objects.all().order_by('supplier_name')
    products = ProductMaster.objects.all().order_by('product_name')
    
    context = {
        'invoice_form': invoice_form,
        'suppliers': suppliers,
        'products': products,
        'current_fy': current_fy,
        'title': 'Add Invoice with Products'
    }
    return render(request, 'purchases/combined_invoice_form.html', context)



def _auto_adjust_advance(invoice, advance_limit=None):
    """Auto-adjust supplier advance against a newly created invoice.
    Returns a message string if advance was used, else empty string."""
    supplier = invoice.supplierid
    inv_total = Decimal(str(invoice.invoice_total or 0))
    inv_paid = Decimal(str(invoice.invoice_paid or 0))
    inv_balance = max(
        Decimal('0'),
        inv_total - inv_paid - Decimal(str(invoice.return_credit_adjusted or 0)),
    )

    if inv_balance <= 0:
        return ''

    advance_used = Decimal('0')
    expected_to_apply = (
        min(inv_balance, max(Decimal('0'), Decimal(str(advance_limit))))
        if advance_limit is not None
        else None
    )
    today = date.today()

    with transaction.atomic():
        advance_qs = list(
            SupplierAdvance.objects.select_for_update().filter(
                supplier=supplier,
                amount__gt=0,
            ).order_by('payment_date', 'advance_id')
        )
        if not advance_qs:
            if advance_limit is not None and Decimal(str(advance_limit)) > 0:
                raise ValueError(
                    'Supplier advance balance changed. Please reload and try again.'
                )
            return ''
        remaining_to_apply = min(
            inv_balance,
            max(Decimal('0'), Decimal(str(advance_limit))).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP
            )
            if advance_limit is not None
            else inv_balance,
        )
        for adv in advance_qs:
            if inv_balance <= 0 or remaining_to_apply <= 0:
                break
            adv_amount = Decimal(str(adv.amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            apply_adv = min(adv_amount, inv_balance, remaining_to_apply)

            payment = InvoicePaid.objects.create(
                ip_invoiceid=invoice,
                payment_date=today,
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
                entry_date=today,
                invoice_ref=invoice.invoice_no,
                narration=f'Advance adjusted against Invoice {invoice.invoice_no}',
                supplier_advance=adv,
                invoice_payment=payment,
            )

            inv_balance -= apply_adv
            remaining_to_apply -= apply_adv
            inv_paid += apply_adv
            adv.amount = float(adv_amount - apply_adv)
            adv.save()
            advance_used += apply_adv

        if expected_to_apply is not None and advance_used < expected_to_apply:
            raise ValueError(
                'Supplier advance balance changed. Please reload and try again.'
            )

        if advance_used > 0:
            invoice.invoice_paid = float(inv_paid)
            invoice.payment_status = 'paid' if round(float(inv_balance)) <= 0 else 'partial'
            invoice.save()

    if advance_used > 0:
        return f'(Rs.{advance_used} auto-adjusted from advance)'
    return ''


@login_required
def get_existing_batches(request):
    """API endpoint to get batches from both Purchase and Supplier Challan entries"""
    try:
        product_id = request.GET.get('product_id')
        if not product_id:
            return JsonResponse({'success': False, 'error': 'Product ID required'})

        invoice_date = request.GET.get('invoice_date')
        cutoff_date = None
        if invoice_date:
            try:
                cutoff_date = datetime.strptime(invoice_date, '%Y-%m-%d').date()
            except ValueError:
                return JsonResponse({'success': False, 'error': 'Invalid invoice date'})
        
        from .stock_manager import StockManager
        from .models import ReturnPurchaseMaster, ReturnSalesMaster, SupplierChallanMaster
        
        batches_dict = {}
        
        # 1. Get batches from PurchaseMaster
        purchase_queryset = PurchaseMaster.objects.filter(productid=product_id)
        if cutoff_date:
            purchase_queryset = purchase_queryset.filter(
                product_invoiceid__invoice_date__lte=cutoff_date
            )
        purchase_batches = purchase_queryset.values(
            'product_batch_no', 'product_expiry', 'product_MRP', 'product_purchase_rate'
        ).distinct()
        
        for batch in purchase_batches:
            batch_no = batch['product_batch_no']
            try:
                batch_stock_info = StockManager._get_batch_stock(product_id, batch_no)
                current_stock = batch_stock_info['batch_stock']
            except Exception:
                total_purchased = PurchaseMaster.objects.filter(
                    productid=product_id, product_batch_no=batch_no
                ).aggregate(total=Sum('product_quantity'))['total'] or 0
                total_sold = SalesMaster.objects.filter(
                    productid=product_id, product_batch_no=batch_no
                ).aggregate(total=Sum('sale_quantity'))['total'] or 0
                purchase_returns = ReturnPurchaseMaster.objects.filter(
                    returnproductid=product_id, returnproduct_batch_no=batch_no
                ).aggregate(total=Sum('returnproduct_quantity'))['total'] or 0
                sales_returns = ReturnSalesMaster.objects.filter(
                    return_productid=product_id, return_product_batch_no=batch_no
                ).aggregate(total=Sum('return_sale_quantity'))['total'] or 0
                current_stock = total_purchased - total_sold - purchase_returns + sales_returns
            
            if current_stock >= 0:
                latest_purchase_queryset = PurchaseMaster.objects.filter(
                    productid=product_id, product_batch_no=batch_no
                )
                if cutoff_date:
                    latest_purchase_queryset = latest_purchase_queryset.filter(
                        product_invoiceid__invoice_date__lte=cutoff_date
                    )
                latest_purchase = latest_purchase_queryset.select_related(
                    'product_invoiceid', 'product_supplierid'
                ).order_by('-purchase_entry_date').first()
                
                supplier_challan = None
                if latest_purchase:
                    try:
                        challan = SupplierChallanMaster.objects.filter(
                            product_id=product_id, product_batch_no=batch_no
                        ).select_related('product_challan_id').order_by('-challan_entry_date').first()
                        if challan:
                            supplier_challan = {
                                'challan_no': challan.product_challan_no,
                                'challan_date': challan.product_challan_id.challan_date.strftime('%d-%m-%Y')
                            }
                    except Exception:
                        pass
                
                batches_dict[batch_no] = {
                    'batch_no': batch_no,
                    'expiry': batch['product_expiry'],
                    'mrp': batch['product_MRP'],
                    'purchase_rate': latest_purchase.product_purchase_rate if latest_purchase else batch['product_purchase_rate'],
                    'packing': latest_purchase.product_packing if latest_purchase else '',
                    'rate_a': float(latest_purchase.rate_a) if latest_purchase and latest_purchase.rate_a else 0.0,
                    'rate_b': float(latest_purchase.rate_b) if latest_purchase and latest_purchase.rate_b else 0.0,
                    'rate_c': float(latest_purchase.rate_c) if latest_purchase and latest_purchase.rate_c else 0.0,
                    'free_qty': float(latest_purchase.product_free_qty) if latest_purchase and latest_purchase.product_free_qty else 0.0,
                    'stock': current_stock,
                    'supplier_name': latest_purchase.product_supplierid.supplier_name if latest_purchase else 'N/A',
                    'invoice_no': latest_purchase.product_invoice_no if latest_purchase else 'N/A',
                    'supplier_challan': supplier_challan
                }
        
        # 2. Get batches from SupplierChallanMaster
        challan_queryset = SupplierChallanMaster.objects.filter(product_id=product_id)
        if cutoff_date:
            challan_queryset = challan_queryset.filter(
                product_challan_id__challan_date__lte=cutoff_date
            )
        challan_batches = challan_queryset.values(
            'product_batch_no', 'product_expiry', 'product_mrp', 'product_purchase_rate'
        ).distinct()
        
        for batch in challan_batches:
            batch_no = batch['product_batch_no']
            if batch_no in batches_dict:
                continue
            
            try:
                batch_stock_info = StockManager._get_batch_stock(product_id, batch_no)
                current_stock = batch_stock_info['batch_stock']
            except Exception:
                total_challan = SupplierChallanMaster.objects.filter(
                    product_id=product_id, product_batch_no=batch_no
                ).aggregate(total=Sum('product_quantity'))['total'] or 0
                total_sold = SalesMaster.objects.filter(
                    productid=product_id, product_batch_no=batch_no
                ).aggregate(total=Sum('sale_quantity'))['total'] or 0
                sales_returns = ReturnSalesMaster.objects.filter(
                    return_productid=product_id, return_product_batch_no=batch_no
                ).aggregate(total=Sum('return_sale_quantity'))['total'] or 0
                current_stock = total_challan - total_sold + sales_returns
            
            if current_stock >= 0:
                latest_challan_queryset = SupplierChallanMaster.objects.filter(
                    product_id=product_id, product_batch_no=batch_no
                )
                if cutoff_date:
                    latest_challan_queryset = latest_challan_queryset.filter(
                        product_challan_id__challan_date__lte=cutoff_date
                    )
                latest_challan = latest_challan_queryset.select_related(
                    'product_challan_id', 'product_suppliername'
                ).order_by('-challan_entry_date').first()
                
                batches_dict[batch_no] = {
                    'batch_no': batch_no,
                    'expiry': batch['product_expiry'],
                    'mrp': batch['product_mrp'],
                    'purchase_rate': latest_challan.product_purchase_rate if latest_challan else batch['product_purchase_rate'],
                    'packing': latest_challan.product_packing if latest_challan else '',
                    'rate_a': float(latest_challan.rate_a) if latest_challan and latest_challan.rate_a else 0.0,
                    'rate_b': float(latest_challan.rate_b) if latest_challan and latest_challan.rate_b else 0.0,
                    'rate_c': float(latest_challan.rate_c) if latest_challan and latest_challan.rate_c else 0.0,
                    'free_qty': float(latest_challan.product_free_qty) if latest_challan and latest_challan.product_free_qty else 0.0,
                    'stock': current_stock,
                    'supplier_name': latest_challan.product_suppliername.supplier_name if latest_challan else 'N/A',
                    'invoice_no': 'N/A',
                    'supplier_challan': {
                        'challan_no': latest_challan.product_challan_no,
                        'challan_date': latest_challan.product_challan_id.challan_date.strftime('%d-%m-%Y')
                    } if latest_challan else None
                }
        
        return JsonResponse({'success': True, 'batches': list(batches_dict.values())})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})




@login_required
def cleanup_duplicate_batches(request):
    """Clean up duplicate SaleRateMaster entries to fix product list duplicates"""
    if request.method == 'POST':
        try:
            with transaction.atomic():
                from django.db.models import Count
                
                # Find all duplicate SaleRateMaster entries
                duplicates = SaleRateMaster.objects.values(
                    'productid', 'product_batch_no'
                ).annotate(
                    count=Count('id')
                ).filter(count__gt=1)
                
                cleaned_count = 0
                duplicate_groups = 0
                
                for duplicate in duplicates:
                    # Get all entries for this product-batch combination
                    entries = SaleRateMaster.objects.filter(
                        productid=duplicate['productid'],
                        product_batch_no=duplicate['product_batch_no']
                    ).order_by('id')
                    
                    if entries.count() > 1:
                        duplicate_groups += 1
                        # Keep the first entry, delete the rest
                        entries_to_delete = entries[1:]
                        
                        for entry in entries_to_delete:
                            entry.delete()
                            cleaned_count += 1
                
                return JsonResponse({
                    'success': True,
                    'message': f'Successfully cleaned up {cleaned_count} duplicate entries from {duplicate_groups} product-batch combinations',
                    'cleaned_count': cleaned_count,
                    'duplicate_groups': duplicate_groups
                })
                
        except Exception as e:
            return JsonResponse({
                'success': False,
                'error': f'Error during cleanup: {str(e)}'
            })
    
    return JsonResponse({
        'success': False,
        'error': 'Invalid request method. Use POST.'
    })

@login_required
def get_batch_inventory_status(request):
    """Get current inventory status for a specific batch"""
    if request.method == 'GET':
        try:
            product_id = request.GET.get('product_id')
            batch_no = request.GET.get('batch_no')
            
            if not product_id or not batch_no:
                return JsonResponse({
                    'success': False,
                    'error': 'Product ID and Batch Number are required'
                })
            
            # Get current stock for this batch
            from django.db.models import Sum
            
            # Total purchased quantity
            total_purchased = PurchaseMaster.objects.filter(
                productid=product_id,
                product_batch_no=batch_no
            ).aggregate(total=Sum('product_quantity'))['total'] or 0
            
            # Check if SaleRateMaster entry exists
            sale_rate_count = SaleRateMaster.objects.filter(
                productid_id=product_id,
                product_batch_no=batch_no
            ).count()
            
            return JsonResponse({
                'success': True,
                'product_id': product_id,
                'batch_no': batch_no,
                'total_stock': total_purchased,
                'sale_rate_entries': sale_rate_count,
                'has_duplicates': sale_rate_count > 1
            })
            
        except Exception as e:
            return JsonResponse({
                'success': False,
                'error': str(e)
            })
    
    return JsonResponse({
        'success': False,
        'error': 'Invalid request method'
    })

@login_required
def cleanup_product_duplicates(request):
    """Clean up duplicate entries for a specific product"""
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            product_id = data.get('product_id')
            batch_no = data.get('batch_no')
            
            if not product_id or not batch_no:
                return JsonResponse({
                    'success': False,
                    'error': 'Product ID and Batch Number are required'
                })
            
            with transaction.atomic():
                # Clean SaleRateMaster duplicates for this specific batch
                sale_rate_entries = SaleRateMaster.objects.filter(
                    productid_id=product_id,
                    product_batch_no=batch_no
                ).order_by('id')
                
                cleaned_count = 0
                if sale_rate_entries.count() > 1:
                    # Keep first entry, delete rest
                    entries_to_delete = sale_rate_entries[1:]
                    for entry in entries_to_delete:
                        entry.delete()
                        cleaned_count += 1
                
                return JsonResponse({
                    'success': True,
                    'message': f'Cleaned {cleaned_count} duplicate entries for batch {batch_no}',
                    'cleaned_count': cleaned_count
                })
                
        except Exception as e:
            return JsonResponse({
                'success': False,
                'error': str(e)
            })
    
    return JsonResponse({
        'success': False,
        'error': 'Invalid request method'
    })

@login_required
def get_supplier_challans(request):
    """API endpoint to get challans for a specific supplier"""
    try:
        supplier_id = request.GET.get('supplier_id')
        if not supplier_id:
            return JsonResponse({'success': False, 'error': 'Supplier ID required'})
        
        # Get challans that have entries in SupplierChallanMaster (not yet moved to SupplierChallanMaster2)
        # This ensures that once all products from a challan are invoiced and moved to SupplierChallanMaster2,
        # the challan won't appear in the Pull Challan list anymore
        challan_ids_with_entries = SupplierChallanMaster.objects.filter(
            product_suppliername_id=supplier_id
        ).values_list('product_challan_id', flat=True).distinct()
        
        challans = Challan1.objects.filter(
            challan_id__in=challan_ids_with_entries,
            supplier_id=supplier_id
        ).order_by('-challan_date', '-challan_id')
        
        challan_data = []
        for challan in challans:
            challan_data.append({
                'challan_id': challan.challan_id,
                'challan_no': challan.challan_no,
                'challan_date': challan.challan_date.isoformat(),
                'challan_total': float(challan.challan_total),
                'challan_paid': float(challan.challan_paid),
                'supplier_name': challan.supplier.supplier_name
            })
        
        return JsonResponse({
            'success': True,
            'challans': challan_data
        })
        
    except Exception as e:
        logger.error(f"Error fetching supplier challans: {e}")
        return JsonResponse({
            'success': False,
            'error': str(e)
        })

@login_required
def get_challan_products(request):
    """API endpoint to get products from selected challans"""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method'})
    
    try:
        data = json.loads(request.body)
        challan_ids = data.get('challan_ids', [])
        
        if not challan_ids:
            return JsonResponse({'success': False, 'error': 'No challan IDs provided'})
        
        # Get all products from the selected challans (only from SupplierChallanMaster, not SupplierChallanMaster2)
        # This ensures that once products are moved to SupplierChallanMaster2, they won't appear in Pull Challan list
        challan_products = SupplierChallanMaster.objects.filter(
            product_challan_id__in=challan_ids
        ).select_related('product_id', 'product_suppliername')
        
        products_data = []
        for product in challan_products:
            # Get sale rates - first try from challan, then from SaleRateMaster
            rate_a = float(product.rate_a) if hasattr(product, 'rate_a') and product.rate_a else 0.0
            rate_b = float(product.rate_b) if hasattr(product, 'rate_b') and product.rate_b else 0.0
            rate_c = float(product.rate_c) if hasattr(product, 'rate_c') and product.rate_c else 0.0
            
            # If rates not in challan, try SaleRateMaster
            if rate_a == 0.0 and rate_b == 0.0 and rate_c == 0.0:
                try:
                    sale_rates = SaleRateMaster.objects.get(
                        productid=product.product_id,
                        product_batch_no=product.product_batch_no
                    )
                    rate_a = float(sale_rates.rate_A) if sale_rates.rate_A else 0.0
                    rate_b = float(sale_rates.rate_B) if sale_rates.rate_B else 0.0
                    rate_c = float(sale_rates.rate_C) if sale_rates.rate_C else 0.0
                except SaleRateMaster.DoesNotExist:
                    pass
            
            # Get challan date
            challan_date_str = ''
            if product.product_challan_id:
                try:
                    challan_date_str = product.product_challan_id.challan_date.strftime('%d-%m-%Y')
                except:
                    challan_date_str = ''
            
            product_subtotal = float(product.product_purchase_rate or 0) * float(product.product_quantity or 0)
            discount_amount = float(product.product_discount or 0)
            discount_percentage = (discount_amount / product_subtotal * 100) if product_subtotal else 0.0

            products_data.append({
                'product_id': product.product_id.productid,
                'product_name': product.product_name or '',
                'product_company': product.product_company or '',
                'product_packing': product.product_packing or '',
                'batch_no': product.product_batch_no or '',
                'expiry': product.product_expiry or '',
                'mrp': float(product.product_mrp) if product.product_mrp else 0.0,
                'rate': float(product.product_purchase_rate) if product.product_purchase_rate else 0.0,
                'quantity': float(product.product_quantity) if product.product_quantity else 0.0,
                'free_qty': float(product.product_free_qty) if product.product_free_qty else 0.0,
                'discount': round(discount_percentage, 4),
                'discount_percentage': round(discount_percentage, 4),
                'calculation_mode': 'percentage',
                'cgst': float(product.cgst) if product.cgst is not None else 2.5,
                'sgst': float(product.sgst) if product.sgst is not None else 2.5,
                'rate_a': rate_a,
                'rate_b': rate_b,
                'rate_c': rate_c,
                'challan_no': product.product_challan_no or '',
                'challan_date': challan_date_str
            })
        
        # Preserve challan-level totals when challans are pulled into an invoice.
        total_whole_discount = 0.0
        total_transport_charges = 0.0
        total_tax = 0.0
        selected_challans = Challan1.objects.filter(challan_id__in=challan_ids)
        for challan in selected_challans:
            total_whole_discount += float(challan.whole_discount_amount or 0)
            total_transport_charges += float(challan.transport_charges or 0)
            if challan.total_tax is not None:
                total_tax += float(challan.total_tax)
            else:
                legacy_items = SupplierChallanMaster.objects.filter(
                    product_challan_id=challan
                )
                total_tax += sum(
                    (
                        (item.product_purchase_rate * item.product_quantity - item.product_discount)
                        * (item.cgst + item.sgst) / 100
                    )
                    for item in legacy_items
                )

        return JsonResponse({
            'success': True,
            'products': products_data,
            'total_tax': total_tax,
            'whole_discount_amount': total_whole_discount,
            'transport_charges': total_transport_charges
        })

    except Exception as e:
        logger.error(f"Error fetching challan products: {e}")
        return JsonResponse({
            'success': False,
            'error': str(e)
        })