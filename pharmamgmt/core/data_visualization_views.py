import calendar
import json
from collections import defaultdict
from datetime import date, datetime

from django.contrib.auth.decorators import login_required
from django.db.models import Q, Sum
from django.db.models.functions import TruncMonth
from django.http import JsonResponse
from django.shortcuts import render
from django.utils.dateparse import parse_date

from .models import (
    BatchInventoryCache,
    Challan1,
    ContraEntry,
    CustomerAdvance,
    CustomerChallan,
    InventoryTransaction,
    InvoiceMaster,
    InvoicePaid,
    ProductInventoryCache,
    ProductMaster,
    PurchaseMaster,
    PurchaseReturnInvoicePaid,
    ReturnCreditAdjustment,
    ReturnInvoiceMaster,
    ReturnPurchaseMaster,
    ReturnSalesInvoiceMaster,
    ReturnSalesInvoicePaid,
    ReturnSalesMaster,
    SalesInvoiceMaster,
    SalesInvoicePaid,
    SalesMaster,
    SalesReturnCreditAdjustment,
    StockIssueDetail,
    StockIssueMaster,
    SupplierAdvance,
)


DATASET_OPTIONS = [
    {'id': 'purchases', 'label': 'Purchase invoices', 'group': 'Purchases & Suppliers'},
    {'id': 'supplier_purchases', 'label': 'Supplier-wise purchases', 'group': 'Purchases & Suppliers'},
    {'id': 'product_purchases', 'label': 'Product-wise purchases', 'group': 'Purchases & Suppliers'},
    {'id': 'purchase_returns', 'label': 'Purchase returns', 'group': 'Purchases & Suppliers'},
    {'id': 'supplier_return_by_party', 'label': 'Purchase returns by supplier', 'group': 'Purchases & Suppliers'},
    {'id': 'supplier_refunds', 'label': 'Refunds received from suppliers', 'group': 'Purchases & Suppliers'},
    {'id': 'supplier_payments', 'label': 'Supplier invoice payments (excluding advances)', 'group': 'Purchases & Suppliers'},
    {'id': 'supplier_payment_modes', 'label': 'Supplier payment methods', 'group': 'Purchases & Suppliers'},
    {'id': 'supplier_advances', 'label': 'Supplier advances paid', 'group': 'Purchases & Suppliers'},
    {'id': 'supplier_advance_applied', 'label': 'Supplier advances applied to invoices', 'group': 'Purchases & Suppliers'},
    {'id': 'supplier_credit_applied', 'label': 'Supplier return credits applied', 'group': 'Purchases & Suppliers'},
    {'id': 'supplier_outstanding', 'label': 'Current supplier payables', 'group': 'Purchases & Suppliers'},
    {'id': 'supplier_advance_balance', 'label': 'Current supplier advance balances', 'group': 'Purchases & Suppliers'},
    {'id': 'supplier_challans', 'label': 'Uninvoiced supplier challans', 'group': 'Purchases & Suppliers'},
    {'id': 'product_purchase_units', 'label': 'Product-wise billed purchase units (excl. free)', 'group': 'Purchases & Suppliers'},
    {'id': 'purchase_return_product_units', 'label': 'Purchase return billed units by product (excl. free)', 'group': 'Purchases & Suppliers'},
    {'id': 'sales', 'label': 'Sales invoices', 'group': 'Sales & Customers'},
    {'id': 'customer_sales', 'label': 'Customer-wise sales', 'group': 'Sales & Customers'},
    {'id': 'product_sales', 'label': 'Product-wise sales', 'group': 'Sales & Customers'},
    {'id': 'sales_returns', 'label': 'Sales returns', 'group': 'Sales & Customers'},
    {'id': 'sales_return_by_customer', 'label': 'Sales returns by customer', 'group': 'Sales & Customers'},
    {'id': 'customer_refunds', 'label': 'Refunds paid to customers', 'group': 'Sales & Customers'},
    {'id': 'customer_receipts', 'label': 'Customer invoice receipts (excluding advances)', 'group': 'Sales & Customers'},
    {'id': 'customer_payment_modes', 'label': 'Customer receipt methods', 'group': 'Sales & Customers'},
    {'id': 'customer_advances', 'label': 'Customer advances received', 'group': 'Sales & Customers'},
    {'id': 'customer_advance_applied', 'label': 'Customer advances applied to invoices', 'group': 'Sales & Customers'},
    {'id': 'customer_credit_applied', 'label': 'Customer return credits applied', 'group': 'Sales & Customers'},
    {'id': 'customer_outstanding', 'label': 'Current customer receivables', 'group': 'Sales & Customers'},
    {'id': 'customer_advance_balance', 'label': 'Current customer advance balances', 'group': 'Sales & Customers'},
    {'id': 'customer_challans', 'label': 'Uninvoiced customer challans', 'group': 'Sales & Customers'},
    {'id': 'product_sales_units', 'label': 'Product-wise billed sales units (excl. free)', 'group': 'Sales & Customers'},
    {'id': 'sales_return_product_units', 'label': 'Sales return billed units by product (excl. free)', 'group': 'Sales & Customers'},
    {'id': 'purchase_return_products', 'label': 'Purchase returns by product', 'group': 'Purchases & Suppliers'},
    {'id': 'sales_return_products', 'label': 'Sales returns by product', 'group': 'Sales & Customers'},
    {'id': 'stock_issue_value', 'label': 'Stock issue value', 'group': 'Inventory & Operations'},
    {'id': 'stock_issue_types', 'label': 'Stock issues by type', 'group': 'Inventory & Operations'},
    {'id': 'stock_issue_quantity', 'label': 'Stock issue quantity by product', 'group': 'Inventory & Operations'},
    {'id': 'inventory_movement', 'label': 'Inventory movement by transaction type', 'group': 'Inventory & Operations'},
    {'id': 'inventory_units_category', 'label': 'Current stock quantity by category', 'group': 'Inventory & Operations'},
    {'id': 'inventory_value_category', 'label': 'Current stock value by category', 'group': 'Inventory & Operations'},
    {'id': 'inventory_units_product', 'label': 'Current stock quantity by product', 'group': 'Inventory & Operations'},
    {'id': 'inventory_value_product', 'label': 'Current stock value by product', 'group': 'Inventory & Operations'},
    {'id': 'low_stock', 'label': 'Low-stock products', 'group': 'Inventory & Operations'},
    {'id': 'expired_stock', 'label': 'Expired stock by product', 'group': 'Inventory & Operations'},
    {'id': 'expiring_stock', 'label': 'Expiring-soon stock by product', 'group': 'Inventory & Operations'},
    {'id': 'contra_entries', 'label': 'Cash and bank contra transfers', 'group': 'Finance'},
]

DATASET_BY_ID = {option['id']: option for option in DATASET_OPTIONS}
PRODUCT_FILTER_DATASET_IDS = {
    'product_purchases',
    'purchase_return_products',
    'product_purchase_units',
    'purchase_return_product_units',
    'product_sales',
    'sales_return_products',
    'product_sales_units',
    'sales_return_product_units',
    'stock_issue_quantity',
    'inventory_units_category',
    'inventory_value_category',
    'inventory_units_product',
    'inventory_value_product',
    'low_stock',
    'expired_stock',
    'expiring_stock',
}
for dataset_option in DATASET_OPTIONS:
    if dataset_option['id'] in PRODUCT_FILTER_DATASET_IDS:
        dataset_option['product_filter'] = True

CHART_OPTIONS = [
    {'id': 'bar_column', 'label': 'Bar and Column Charts'},
    {'id': 'bullet', 'label': 'Bullet Graphs'},
    {'id': 'radar', 'label': 'Radar Chart'},
    {'id': 'line', 'label': 'Line Charts'},
    {'id': 'area', 'label': 'Area Charts'},
    {'id': 'waterfall', 'label': 'Waterfall Charts'},
    {'id': 'gantt', 'label': 'Gantt Charts'},
    {'id': 'pie_donut', 'label': 'Pie and Donut Charts'},
    {'id': 'treemap', 'label': 'Treemaps'},
    {'id': 'stacked', 'label': 'Stacked Bar or Area Charts'},
    {'id': 'histogram', 'label': 'Histograms'},
    {'id': 'box', 'label': 'Box Plots'},
    {'id': 'violin', 'label': 'Violin Plots'},
    {'id': 'scatter_bubble', 'label': 'Scatter and Bubble Plots'},
    {'id': 'heatmap', 'label': 'Heatmaps'},
    {'id': 'pareto', 'label': 'Pareto Charts'},
    {'id': 'funnel', 'label': 'Funnel Charts'},
    {'id': 'sunburst', 'label': 'Sunburst Charts'},
    {'id': 'step', 'label': 'Step Charts'},
    {'id': 'cumulative', 'label': 'Cumulative Trend Charts'},
    {'id': 'polar_bar', 'label': 'Polar Bar Charts'},
    {'id': 'ecdf', 'label': 'Cumulative Distribution (ECDF)'},
]


def _financial_year_start(today):
    return date(today.year if today.month >= 4 else today.year - 1, 4, 1)


def _month_keys(start_date, end_date):
    month = date(start_date.year, start_date.month, 1)
    last = date(end_date.year, end_date.month, 1)
    months = []
    while month <= last:
        months.append(month)
        month = date(
            month.year + (1 if month.month == 12 else 0),
            1 if month.month == 12 else month.month + 1,
            1,
        )
    return months


def _empty_time_values(start_date, end_date):
    months = _month_keys(start_date, end_date)
    return (
        [month.strftime('%b %Y') for month in months],
        {month.strftime('%Y-%m'): 0.0 for month in months},
    )


def _time_payload(dataset_id, start_date, end_date, rows, unit='₹'):
    option = DATASET_BY_ID[dataset_id]
    labels, values_by_month = _empty_time_values(start_date, end_date)
    for row in rows:
        period = row.get('period')
        if period is None:
            continue
        if isinstance(period, datetime):
            period = period.date()
        values_by_month[period.strftime('%Y-%m')] += float(row.get('value') or 0)
    values = [
        values_by_month[month.strftime('%Y-%m')]
        for month in _month_keys(start_date, end_date)
    ]
    return {
        'id': dataset_id,
        'title': option['label'],
        'kind': 'time',
        'unit': unit,
        'labels': labels,
        'values': values,
        'total': round(sum(values), 2),
    }


def _monthly_aggregate(queryset, date_field, value_field, start_date, end_date, is_datetime=False):
    date_lookup = f'{date_field}__date__range' if is_datetime else f'{date_field}__range'
    return list(
        queryset.filter(**{date_lookup: (start_date, end_date)})
        .annotate(period=TruncMonth(date_field))
        .values('period')
        .annotate(value=Sum(value_field))
        .order_by('period')
    )


def _category_payload(dataset_id, rows, unit='₹', limit=12, dimension=None, period_type='period'):
    option = DATASET_BY_ID[dataset_id]
    ordered = sorted(
        [(str(label or 'Unspecified'), float(value or 0)) for label, value in rows],
        key=lambda item: abs(item[1]),
        reverse=True,
    )
    if limit and len(ordered) > limit:
        remaining = sum(value for _, value in ordered[limit:])
        ordered = ordered[:limit] + [('Other', remaining)]
    payload = {
        'id': dataset_id,
        'title': option['label'],
        'kind': 'category',
        'unit': unit,
        'labels': [label for label, _ in ordered],
        'values': [round(value, 2) for _, value in ordered],
        'total': round(sum(value for _, value in ordered), 2),
    }
    if dimension:
        payload['dimension'] = dimension
        payload['period_type'] = period_type
    return payload


def _sales_invoice_summaries(start_date=None, end_date=None):
    invoices = SalesInvoiceMaster.objects.select_related('customerid')
    if start_date and end_date:
        invoices = invoices.filter(sales_invoice_date__range=(start_date, end_date))
    invoices = list(invoices.order_by('sales_invoice_date', 'sales_invoice_no'))
    invoice_ids = [invoice.sales_invoice_no for invoice in invoices]
    line_totals = defaultdict(lambda: {'products': 0.0, 'tax': 0.0})
    if invoice_ids:
        sale_lines = SalesMaster.objects.filter(
            sales_invoice_no_id__in=invoice_ids
        ).values(
            'sales_invoice_no_id',
            'sale_rate',
            'sale_quantity',
            'sale_discount',
            'sale_calculation_mode',
            'sale_cgst',
            'sale_sgst',
            'sale_total_amount',
        )
        for line in sale_lines.iterator(chunk_size=2000):
            invoice_id = line['sales_invoice_no_id']
            totals = line_totals[invoice_id]
            totals['products'] += float(line['sale_total_amount'] or 0)
            base = float(line['sale_rate'] or 0) * float(line['sale_quantity'] or 0)
            discount = float(line['sale_discount'] or 0)
            if line['sale_calculation_mode'] == 'percentage':
                discount = base * discount / 100
            taxable = base - discount
            totals['tax'] += taxable * (
                float(line['sale_cgst'] or 0) + float(line['sale_sgst'] or 0)
            ) / 100

    credit_by_invoice = {}
    if invoice_ids:
        credit_rows = SalesReturnCreditAdjustment.objects.filter(
            sales_invoice_id__in=invoice_ids
        ).values('sales_invoice_id').annotate(value=Sum('amount'))
        credit_by_invoice = {
            row['sales_invoice_id']: float(row['value'] or 0)
            for row in credit_rows
        }

    result = []
    for invoice in invoices:
        totals = line_totals[invoice.sales_invoice_no]
        products_total = totals['products']
        if invoice.total_tax is not None:
            products_total += float(invoice.total_tax or 0) - totals['tax']
        raw_total = (
            products_total
            + float(invoice.sales_transport_charges or 0)
            - float(invoice.whole_discount_amount or 0)
        )
        result.append({
            'date': invoice.sales_invoice_date,
            'customer': invoice.customerid.customer_name,
            'total': float(round(raw_total)),
            'paid': float(invoice.sales_invoice_paid or 0),
            'credit': credit_by_invoice.get(invoice.sales_invoice_no, 0.0),
        })
    return result


def _sales_invoice_time_rows(start_date, end_date):
    totals = defaultdict(float)
    for invoice in _sales_invoice_summaries(start_date, end_date):
        totals[date(invoice['date'].year, invoice['date'].month, 1)] += invoice['total']
    return [{'period': period, 'value': value} for period, value in totals.items()]


def _supplier_advance_rows(start_date, end_date, customer=False):
    if customer:
        advances = CustomerAdvance.objects.select_related('customer').prefetch_related(
            'applications', 'ledger_entries'
        ).filter(receipt_date__range=(start_date, end_date))
        party_attr = 'customer'
        date_attr = 'receipt_date'
        payment_amount_attr = 'sales_payment_amount'
    else:
        advances = SupplierAdvance.objects.select_related('supplier').prefetch_related(
            'applications', 'ledger_entries'
        ).filter(payment_date__range=(start_date, end_date))
        party_attr = 'supplier'
        date_attr = 'payment_date'
        payment_amount_attr = 'payment_amount'

    rows = []
    for advance in advances:
        entries = [
            entry for entry in advance.ledger_entries.all()
            if entry.entry_type == 'advance_in'
        ]
        amount = sum(float(entry.amount or 0) for entry in entries)
        if not amount:
            amount = float(advance.amount or 0) + sum(
                float(getattr(payment, payment_amount_attr) or 0)
                for payment in advance.applications.all()
            )
        rows.append({
            'date': getattr(advance, date_attr),
            'party': getattr(advance, party_attr),
            'amount': amount,
        })
    return rows


def _supplier_outstanding_rows():
    rows = InvoiceMaster.objects.values(
        'invoiceid',
        'supplierid__supplier_name',
        'invoice_total',
        'invoice_paid',
    ).annotate(credit=Sum('applied_return_credits__amount'))
    totals = defaultdict(float)
    for row in rows:
        due = max(
            0,
            float(row['invoice_total'] or 0)
            - float(row['invoice_paid'] or 0)
            - float(row['credit'] or 0),
        )
        totals[row['supplierid__supplier_name']] += due
    return list(totals.items())


def _customer_outstanding_rows():
    totals = defaultdict(float)
    for invoice in _sales_invoice_summaries():
        due = max(0, invoice['total'] - invoice['paid'] - invoice['credit'])
        totals[invoice['customer']] += due
    return list(totals.items())


def _filter_by_products(queryset, product_field, product_ids):
    if product_ids:
        return queryset.filter(**{f'{product_field}__in': product_ids})
    return queryset


def _current_dataset(dataset_id, product_ids=None):
    if dataset_id == 'supplier_outstanding':
        return _category_payload(dataset_id, _supplier_outstanding_rows())
    if dataset_id == 'customer_outstanding':
        return _category_payload(dataset_id, _customer_outstanding_rows())
    if dataset_id == 'supplier_advance_balance':
        rows = SupplierAdvance.objects.values(
            'supplier__supplier_name'
        ).annotate(value=Sum('amount'))
        return _category_payload(
            dataset_id,
            [(row['supplier__supplier_name'], row['value']) for row in rows],
        )
    if dataset_id == 'customer_advance_balance':
        rows = CustomerAdvance.objects.values(
            'customer__customer_name'
        ).annotate(value=Sum('amount'))
        return _category_payload(
            dataset_id,
            [(row['customer__customer_name'], row['value']) for row in rows],
        )
    if dataset_id == 'inventory_units_category':
        rows = _filter_by_products(
            ProductInventoryCache.objects.all(),
            'product',
            product_ids,
        ).values(
            'product__product_category'
        ).annotate(value=Sum('total_stock'))
        return _category_payload(
            dataset_id,
            [(row['product__product_category'], row['value']) for row in rows],
            unit='Units',
        )
    if dataset_id == 'inventory_value_category':
        rows = _filter_by_products(
            ProductInventoryCache.objects.all(),
            'product',
            product_ids,
        ).values(
            'product__product_category'
        ).annotate(value=Sum('total_stock_value'))
        return _category_payload(
            dataset_id,
            [(row['product__product_category'], row['value']) for row in rows],
        )
    if dataset_id == 'inventory_units_product':
        rows = _filter_by_products(
            ProductInventoryCache.objects.all(),
            'product',
            product_ids,
        ).values(
            'product__product_name', 'product__product_company'
        ).annotate(value=Sum('total_stock'))
        return _category_payload(
            dataset_id,
            [
                (f"{row['product__product_name']} · {row['product__product_company']}", row['value'])
                for row in rows
            ],
            unit='Units',
            dimension='product',
            period_type='snapshot',
        )
    if dataset_id == 'inventory_value_product':
        rows = _filter_by_products(
            ProductInventoryCache.objects.all(),
            'product',
            product_ids,
        ).values(
            'product__product_name', 'product__product_company'
        ).annotate(value=Sum('total_stock_value'))
        return _category_payload(
            dataset_id,
            [
                (f"{row['product__product_name']} · {row['product__product_company']}", row['value'])
                for row in rows
            ],
            dimension='product',
            period_type='snapshot',
        )
    if dataset_id == 'low_stock':
        rows = _filter_by_products(
            ProductInventoryCache.objects.filter(stock_status='low_stock'),
            'product',
            product_ids,
        ).values(
            'product__product_name', 'product__product_company'
        ).annotate(value=Sum('total_stock'))
        return _category_payload(
            dataset_id,
            [
                (f"{row['product__product_name']} · {row['product__product_company']}", row['value'])
                for row in rows
            ],
            unit='Units',
        )
    if dataset_id in {'expired_stock', 'expiring_stock'}:
        status = 'expired' if dataset_id == 'expired_stock' else 'expiring_soon'
        rows = _filter_by_products(
            BatchInventoryCache.objects.filter(
                expiry_status=status,
                total_stock__gt=0,
            ),
            'product',
            product_ids,
        ).values(
            'product__product_name', 'product__product_company'
        ).annotate(value=Sum('total_stock'))
        return _category_payload(
            dataset_id,
            [
                (f"{row['product__product_name']} · {row['product__product_company']}", row['value'])
                for row in rows
            ],
            unit='Units',
        )
    return None


def _build_dataset(dataset_id, start_date, end_date, product_ids=None):
    current = _current_dataset(dataset_id, product_ids)
    if current is not None:
        return current

    if dataset_id == 'purchases':
        return _time_payload(dataset_id, start_date, end_date, _monthly_aggregate(
            InvoiceMaster.objects.all(), 'invoice_date', 'invoice_total',
            start_date, end_date,
        ))
    if dataset_id == 'supplier_purchases':
        rows = InvoiceMaster.objects.filter(
            invoice_date__range=(start_date, end_date)
        ).values('supplierid__supplier_name').annotate(value=Sum('invoice_total'))
        return _category_payload(
            dataset_id,
            [(row['supplierid__supplier_name'], row['value']) for row in rows],
        )
    if dataset_id == 'product_purchases':
        rows = _filter_by_products(
            PurchaseMaster.objects.filter(
                purchase_entry_date__date__range=(start_date, end_date)
            ),
            'productid',
            product_ids,
        ).values(
            'productid__product_name', 'productid__product_company'
        ).annotate(value=Sum('total_amount'))
        return _category_payload(
            dataset_id,
            [
                (f"{row['productid__product_name']} · {row['productid__product_company']}", row['value'])
                for row in rows
            ],
            dimension='product',
        )
    if dataset_id == 'purchase_returns':
        return _time_payload(dataset_id, start_date, end_date, _monthly_aggregate(
            ReturnInvoiceMaster.objects.all(), 'returninvoice_date',
            'returninvoice_total', start_date, end_date,
        ))
    if dataset_id == 'supplier_return_by_party':
        rows = ReturnInvoiceMaster.objects.filter(
            returninvoice_date__range=(start_date, end_date)
        ).values('returnsupplierid__supplier_name').annotate(
            value=Sum('returninvoice_total')
        )
        return _category_payload(
            dataset_id,
            [(row['returnsupplierid__supplier_name'], row['value']) for row in rows],
        )
    if dataset_id == 'purchase_return_products':
        rows = _filter_by_products(
            ReturnPurchaseMaster.objects.filter(
                returninvoiceid__returninvoice_date__range=(start_date, end_date)
            ),
            'returnproductid',
            product_ids,
        ).values(
            'returnproductid__product_name', 'returnproductid__product_company'
        ).annotate(
            value=Sum('returntotal_amount')
        )
        return _category_payload(
            dataset_id,
            [
                (f"{row['returnproductid__product_name']} · {row['returnproductid__product_company']}", row['value'])
                for row in rows
            ],
            dimension='product',
        )
    if dataset_id == 'product_purchase_units':
        rows = _filter_by_products(
            PurchaseMaster.objects.filter(
                purchase_entry_date__date__range=(start_date, end_date)
            ),
            'productid',
            product_ids,
        ).values(
            'productid__product_name', 'productid__product_company'
        ).annotate(value=Sum('product_quantity'))
        return _category_payload(
            dataset_id,
            [
                (f"{row['productid__product_name']} · {row['productid__product_company']}", row['value'])
                for row in rows
            ],
            unit='Units',
            dimension='product',
        )
    if dataset_id == 'purchase_return_product_units':
        rows = _filter_by_products(
            ReturnPurchaseMaster.objects.filter(
                returninvoiceid__returninvoice_date__range=(start_date, end_date)
            ),
            'returnproductid',
            product_ids,
        ).values(
            'returnproductid__product_name', 'returnproductid__product_company'
        ).annotate(value=Sum('returnproduct_quantity'))
        return _category_payload(
            dataset_id,
            [
                (f"{row['returnproductid__product_name']} · {row['returnproductid__product_company']}", row['value'])
                for row in rows
            ],
            unit='Units',
            dimension='product',
        )
    if dataset_id == 'supplier_refunds':
        return _time_payload(dataset_id, start_date, end_date, _monthly_aggregate(
            PurchaseReturnInvoicePaid.objects.all(), 'pr_payment_date',
            'pr_payment_amount', start_date, end_date,
        ))
    if dataset_id == 'supplier_payments':
        payments = InvoicePaid.objects.filter(payment_amount__gt=0).exclude(
            Q(supplier_advance__isnull=False) | Q(payment_mode__iexact='Supplier Advance')
        )
        return _time_payload(dataset_id, start_date, end_date, _monthly_aggregate(
            payments, 'payment_date', 'payment_amount', start_date, end_date,
        ))
    if dataset_id == 'supplier_payment_modes':
        rows = InvoicePaid.objects.filter(
            payment_date__range=(start_date, end_date),
            payment_amount__gt=0,
        ).exclude(
            Q(supplier_advance__isnull=False) | Q(payment_mode__iexact='Supplier Advance')
        ).values('payment_mode').annotate(value=Sum('payment_amount'))
        return _category_payload(
            dataset_id,
            [(row['payment_mode'], row['value']) for row in rows],
        )
    if dataset_id == 'supplier_advances':
        rows = _supplier_advance_rows(start_date, end_date)
        return _time_payload(dataset_id, start_date, end_date, [
            {'period': row['date'].replace(day=1), 'value': row['amount']}
            for row in rows
        ])
    if dataset_id == 'supplier_advance_applied':
        payments = InvoicePaid.objects.filter(payment_amount__gt=0).filter(
            Q(supplier_advance__isnull=False) | Q(payment_mode__iexact='Supplier Advance')
        )
        return _time_payload(dataset_id, start_date, end_date, _monthly_aggregate(
            payments, 'payment_date', 'payment_amount', start_date, end_date,
        ))
    if dataset_id == 'supplier_credit_applied':
        return _time_payload(dataset_id, start_date, end_date, _monthly_aggregate(
            ReturnCreditAdjustment.objects.all(), 'adjustment_date', 'amount',
            start_date, end_date,
        ))
    if dataset_id == 'supplier_challans':
        challans = Challan1.objects.filter(is_invoiced=False)
        return _time_payload(dataset_id, start_date, end_date, _monthly_aggregate(
            challans, 'challan_date', 'challan_total', start_date, end_date,
        ))
    if dataset_id == 'sales':
        return _time_payload(dataset_id, start_date, end_date, _sales_invoice_time_rows(
            start_date, end_date,
        ))
    if dataset_id == 'customer_sales':
        totals = defaultdict(float)
        for invoice in _sales_invoice_summaries(start_date, end_date):
            totals[invoice['customer']] += invoice['total']
        return _category_payload(dataset_id, list(totals.items()))
    if dataset_id == 'product_sales':
        rows = _filter_by_products(
            SalesMaster.objects.filter(
                sales_invoice_no__sales_invoice_date__range=(start_date, end_date)
            ),
            'productid',
            product_ids,
        ).values(
            'productid__product_name', 'productid__product_company'
        ).annotate(value=Sum('sale_total_amount'))
        return _category_payload(
            dataset_id,
            [
                (f"{row['productid__product_name']} · {row['productid__product_company']}", row['value'])
                for row in rows
            ],
            dimension='product',
        )
    if dataset_id == 'sales_returns':
        return _time_payload(dataset_id, start_date, end_date, _monthly_aggregate(
            ReturnSalesInvoiceMaster.objects.all(), 'return_sales_invoice_date',
            'return_sales_invoice_total', start_date, end_date,
        ))
    if dataset_id == 'sales_return_by_customer':
        rows = ReturnSalesInvoiceMaster.objects.filter(
            return_sales_invoice_date__range=(start_date, end_date)
        ).values('return_sales_customerid__customer_name').annotate(
            value=Sum('return_sales_invoice_total')
        )
        return _category_payload(
            dataset_id,
            [(row['return_sales_customerid__customer_name'], row['value']) for row in rows],
        )
    if dataset_id == 'sales_return_products':
        rows = _filter_by_products(
            ReturnSalesMaster.objects.filter(
                return_sales_invoice_no__return_sales_invoice_date__range=(start_date, end_date)
            ),
            'return_productid',
            product_ids,
        ).values(
            'return_productid__product_name', 'return_productid__product_company'
        ).annotate(
            value=Sum('return_sale_total_amount')
        )
        return _category_payload(
            dataset_id,
            [
                (f"{row['return_productid__product_name']} · {row['return_productid__product_company']}", row['value'])
                for row in rows
            ],
            dimension='product',
        )
    if dataset_id == 'product_sales_units':
        rows = _filter_by_products(
            SalesMaster.objects.filter(
                sales_invoice_no__sales_invoice_date__range=(start_date, end_date)
            ),
            'productid',
            product_ids,
        ).values(
            'productid__product_name', 'productid__product_company'
        ).annotate(value=Sum('sale_quantity'))
        return _category_payload(
            dataset_id,
            [
                (f"{row['productid__product_name']} · {row['productid__product_company']}", row['value'])
                for row in rows
            ],
            unit='Units',
            dimension='product',
        )
    if dataset_id == 'sales_return_product_units':
        rows = _filter_by_products(
            ReturnSalesMaster.objects.filter(
                return_sales_invoice_no__return_sales_invoice_date__range=(start_date, end_date)
            ),
            'return_productid',
            product_ids,
        ).values(
            'return_productid__product_name', 'return_productid__product_company'
        ).annotate(value=Sum('return_sale_quantity'))
        return _category_payload(
            dataset_id,
            [
                (f"{row['return_productid__product_name']} · {row['return_productid__product_company']}", row['value'])
                for row in rows
            ],
            unit='Units',
            dimension='product',
        )
    if dataset_id == 'customer_refunds':
        return _time_payload(dataset_id, start_date, end_date, _monthly_aggregate(
            ReturnSalesInvoicePaid.objects.all(), 'return_sales_payment_date',
            'return_sales_payment_amount', start_date, end_date, is_datetime=True,
        ))
    if dataset_id == 'customer_receipts':
        payments = SalesInvoicePaid.objects.filter(
            sales_payment_amount__gt=0
        ).exclude(
            Q(customer_advance__isnull=False)
            | Q(sales_payment_mode__iexact='Customer Advance')
        )
        return _time_payload(dataset_id, start_date, end_date, _monthly_aggregate(
            payments, 'sales_payment_date', 'sales_payment_amount',
            start_date, end_date,
        ))
    if dataset_id == 'customer_payment_modes':
        rows = SalesInvoicePaid.objects.filter(
            sales_payment_date__range=(start_date, end_date),
            sales_payment_amount__gt=0,
        ).exclude(
            Q(customer_advance__isnull=False)
            | Q(sales_payment_mode__iexact='Customer Advance')
        ).values('sales_payment_mode').annotate(value=Sum('sales_payment_amount'))
        return _category_payload(
            dataset_id,
            [(row['sales_payment_mode'], row['value']) for row in rows],
        )
    if dataset_id == 'customer_advances':
        rows = _supplier_advance_rows(start_date, end_date, customer=True)
        return _time_payload(dataset_id, start_date, end_date, [
            {'period': row['date'].replace(day=1), 'value': row['amount']}
            for row in rows
        ])
    if dataset_id == 'customer_advance_applied':
        payments = SalesInvoicePaid.objects.filter(
            sales_payment_amount__gt=0
        ).filter(
            Q(customer_advance__isnull=False)
            | Q(sales_payment_mode__iexact='Customer Advance')
        )
        return _time_payload(dataset_id, start_date, end_date, _monthly_aggregate(
            payments, 'sales_payment_date', 'sales_payment_amount',
            start_date, end_date,
        ))
    if dataset_id == 'customer_credit_applied':
        return _time_payload(dataset_id, start_date, end_date, _monthly_aggregate(
            SalesReturnCreditAdjustment.objects.all(), 'adjustment_date', 'amount',
            start_date, end_date,
        ))
    if dataset_id == 'customer_challans':
        challans = CustomerChallan.objects.filter(is_invoiced=False)
        return _time_payload(dataset_id, start_date, end_date, _monthly_aggregate(
            challans, 'customer_challan_date', 'challan_total',
            start_date, end_date,
        ))
    if dataset_id == 'stock_issue_value':
        return _time_payload(dataset_id, start_date, end_date, _monthly_aggregate(
            StockIssueMaster.objects.all(), 'issue_date', 'total_value',
            start_date, end_date,
        ))
    if dataset_id == 'stock_issue_types':
        rows = StockIssueMaster.objects.filter(
            issue_date__range=(start_date, end_date)
        ).values('issue_type').annotate(value=Sum('total_value'))
        return _category_payload(
            dataset_id,
            [(row['issue_type'], row['value']) for row in rows],
        )
    if dataset_id == 'stock_issue_quantity':
        rows = _filter_by_products(
            StockIssueDetail.objects.filter(
                issue__issue_date__range=(start_date, end_date)
            ),
            'product',
            product_ids,
        ).values(
            'product__product_name', 'product__product_company'
        ).annotate(value=Sum('quantity_issued'))
        return _category_payload(
            dataset_id,
            [
                (f"{row['product__product_name']} · {row['product__product_company']}", row['value'])
                for row in rows
            ],
            unit='Units',
            dimension='product',
        )
    if dataset_id == 'inventory_movement':
        rows = InventoryTransaction.objects.filter(
            transaction_date__date__range=(start_date, end_date)
        ).values('transaction_type').annotate(value=Sum('total_value'))
        return _category_payload(
            dataset_id,
            [(row['transaction_type'], row['value']) for row in rows],
        )
    if dataset_id == 'contra_entries':
        return _time_payload(dataset_id, start_date, end_date, _monthly_aggregate(
            ContraEntry.objects.all(), 'contra_date', 'amount',
            start_date, end_date,
        ))

    raise ValueError(f'Unsupported data selection: {dataset_id}')


@login_required
def data_visualization(request):
    today = date.today()
    start_date = _financial_year_start(today)
    return render(request, 'reports/data_visualization.html', {
        'dataset_options': DATASET_OPTIONS,
        'chart_options': CHART_OPTIONS,
        'from_date': start_date.isoformat(),
        'to_date': today.isoformat(),
    })


@login_required
def data_visualization_products_api(request):
    if request.method != 'GET':
        return JsonResponse(
            {'success': False, 'error': 'Method not allowed'},
            status=405,
        )
    query = request.GET.get('q', '').strip()
    if len(query) < 2:
        return JsonResponse({'success': True, 'products': []})
    if len(query) > 100:
        return JsonResponse(
            {'success': False, 'error': 'Search text must be 100 characters or fewer.'},
            status=400,
        )

    products = ProductMaster.objects.filter(
        Q(product_name__icontains=query)
        | Q(product_company__icontains=query)
    ).order_by(
        'product_name', 'product_company', 'productid'
    ).values(
        'productid', 'product_name', 'product_company'
    )[:30]
    return JsonResponse({
        'success': True,
        'products': [
            {
                'id': str(product['productid']),
                'label': f"{product['product_name']} · {product['product_company']}",
            }
            for product in products
        ],
    })


@login_required
def data_visualization_api(request):
    if request.method != 'POST':
        return JsonResponse(
            {'success': False, 'error': 'Method not allowed'},
            status=405,
        )
    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse(
            {'success': False, 'error': 'Invalid request data.'},
            status=400,
        )

    if not isinstance(payload, dict):
        return JsonResponse(
            {'success': False, 'error': 'Invalid request data.'},
            status=400,
        )
    dataset_ids = payload.get('datasets', [])
    if not isinstance(dataset_ids, list) or not dataset_ids:
        return JsonResponse(
            {'success': False, 'error': 'Select at least one data option.'},
            status=400,
        )
    if any(not isinstance(dataset_id, str) for dataset_id in dataset_ids):
        return JsonResponse(
            {'success': False, 'error': 'One or more selected data options are invalid.'},
            status=400,
        )
    dataset_ids = list(dict.fromkeys(dataset_ids))
    unknown_ids = [dataset_id for dataset_id in dataset_ids if dataset_id not in DATASET_BY_ID]
    if unknown_ids:
        return JsonResponse(
            {'success': False, 'error': 'One or more selected data options are invalid.'},
            status=400,
        )

    raw_product_ids = payload.get('product_ids', [])
    if not isinstance(raw_product_ids, list) or any(
        not isinstance(product_id, str)
        or not product_id.isascii()
        or not product_id.isdecimal()
        or len(product_id) > 19
        or int(product_id) < 1
        or int(product_id) > 9223372036854775807
        for product_id in raw_product_ids
    ):
        return JsonResponse(
            {'success': False, 'error': 'One or more selected products are invalid.'},
            status=400,
        )
    product_ids = list(dict.fromkeys(int(product_id) for product_id in raw_product_ids))
    if product_ids:
        if not any(
            DATASET_BY_ID[dataset_id].get('product_filter')
            for dataset_id in dataset_ids
        ):
            return JsonResponse(
                {'success': False, 'error': 'Select a product-based data source to filter products.'},
                status=400,
            )
        valid_product_ids = set(
            ProductMaster.objects.filter(
                productid__in=product_ids
            ).values_list('productid', flat=True)
        )
        if valid_product_ids != set(product_ids):
            return JsonResponse(
                {'success': False, 'error': 'One or more selected products are invalid.'},
                status=400,
            )

    start_date = parse_date(str(payload.get('from_date', '')))
    end_date = parse_date(str(payload.get('to_date', '')))
    if not start_date or not end_date:
        return JsonResponse(
            {'success': False, 'error': 'Choose a valid start and end date.'},
            status=400,
        )
    if start_date > end_date:
        return JsonResponse(
            {'success': False, 'error': 'Start date must be on or before end date.'},
            status=400,
        )
    if (end_date - start_date).days > 3653:
        return JsonResponse(
            {'success': False, 'error': 'Choose a date range of 10 years or less.'},
            status=400,
        )

    datasets = {}
    for dataset_id in dataset_ids:
        datasets[dataset_id] = _build_dataset(
            dataset_id,
            start_date,
            end_date,
            product_ids,
        )

    return JsonResponse({
        'success': True,
        'from_date': start_date.isoformat(),
        'to_date': end_date.isoformat(),
        'datasets': datasets,
        'product_ids': product_ids,
    })
