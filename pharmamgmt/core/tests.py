from datetime import date
from contextlib import nullcontext
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.db import transaction
from django.forms.utils import ErrorDict
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.template.loader import get_template

from core import backup_views
from core import combined_invoice_view
from core import customer_settlement
from core import data_visualization_views
from core import ledger_views
from core import models
from core import reorder_level_views
from core import signals
from core import utils
from core import unified_payment_view
from core import views
from core.forms import InvoiceForm
from core.year_filter_utils import get_financial_year_label, get_financial_year_start


class DataVisualizationApiValidationTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def post_payload(self, payload):
        request = self.factory.post(
            '/api/data-visualization/',
            data=json.dumps(payload),
            content_type='application/json',
        )
        request.user = MagicMock(is_authenticated=True)
        return data_visualization_views.data_visualization_api(request)

    def test_requires_at_least_one_known_dataset(self):
        response = self.post_payload({
            'datasets': [],
            'from_date': '2026-04-01',
            'to_date': '2026-04-30',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('Select at least one', json.loads(response.content)['error'])

        response = self.post_payload({
            'datasets': ['not-a-dataset'],
            'from_date': '2026-04-01',
            'to_date': '2026-04-30',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('invalid', json.loads(response.content)['error'])

    def test_rejects_invalid_date_ranges(self):
        response = self.post_payload({
            'datasets': ['purchases'],
            'from_date': '2026-05-01',
            'to_date': '2026-04-30',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('on or before', json.loads(response.content)['error'])

        response = self.post_payload({
            'datasets': ['purchases'],
            'from_date': '2010-01-01',
            'to_date': '2026-04-30',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('10 years or less', json.loads(response.content)['error'])

    def test_rejects_invalid_product_selection(self):
        response = self.post_payload({
            'datasets': ['product_sales'],
            'product_ids': [1],
            'from_date': '2026-04-01',
            'to_date': '2026-04-30',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('selected products are invalid', json.loads(response.content)['error'])


class DataVisualizationProductDatasetTests(SimpleTestCase):
    def test_purchase_units_are_grouped_by_product_and_company(self):
        query = MagicMock()
        query.filter.return_value = query
        query.values.return_value.annotate.return_value = [{
            'productid__product_name': 'Pain Relief',
            'productid__product_company': 'Acme',
            'value': 12,
        }]
        start_date = date(2026, 4, 1)
        end_date = date(2026, 4, 30)

        with patch.object(
            data_visualization_views.PurchaseMaster.objects,
            'filter',
            return_value=query,
        ) as purchase_filter:
            payload = data_visualization_views._build_dataset(
                'product_purchase_units',
                start_date,
                end_date,
                [17],
            )

        purchase_filter.assert_called_once_with(
            purchase_entry_date__date__range=(start_date, end_date),
        )
        query.values.assert_called_once_with(
            'productid__product_name',
            'productid__product_company',
        )
        query.filter.assert_called_once_with(productid__in=[17])
        self.assertEqual(payload['dimension'], 'product')
        self.assertEqual(payload['period_type'], 'period')
        self.assertEqual(payload['unit'], 'Units')
        self.assertEqual(payload['labels'], ['Pain Relief · Acme'])
        self.assertEqual(payload['values'], [12.0])

    def test_product_search_returns_name_and_company(self):
        request = RequestFactory().get(
            '/api/data-visualization/products/',
            {'q': 'pain'},
        )
        request.user = MagicMock(is_authenticated=True)
        products = MagicMock()
        ordered_products = MagicMock()
        products.order_by.return_value = ordered_products
        ordered_products.values.return_value.__getitem__.return_value = [{
            'productid': 17,
            'product_name': 'Pain Relief',
            'product_company': 'Acme',
        }]
        with patch.object(
            data_visualization_views.ProductMaster.objects,
            'filter',
            return_value=products,
        ):
            response = data_visualization_views.data_visualization_products_api(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            json.loads(response.content)['products'],
            [{'id': '17', 'label': 'Pain Relief · Acme'}],
        )


class DataVisualizationPageTests(SimpleTestCase):
    @override_settings(USE_TZ=False)
    def test_page_uses_date_default_without_timezone_conversion(self):
        request = RequestFactory().get('/data-visualization/')
        with patch.object(
            data_visualization_views,
            'render',
            return_value=object(),
        ) as render:
            data_visualization_views.data_visualization.__wrapped__(request)

        context = render.call_args.args[2]
        self.assertEqual(context['to_date'], date.today().isoformat())


class CustomerLedgerSalesTotalTests(SimpleTestCase):
    def test_orphan_customer_advance_adjustment_is_hidden(self):
        customer = MagicMock(customerid=1)
        orphan = MagicMock(
            entry_type='adjusted',
            invoice_ref='GVP000006',
            entry_date=date(2026, 9, 11),
            amount=38.25,
            customer_advance_id=None,
        )

        with patch.object(
            ledger_views.SalesInvoiceMaster.objects,
            'filter',
            return_value=MagicMock(
                values_list=MagicMock(return_value=[]),
            ),
        ), patch.object(
            ledger_views.SalesInvoicePaid.objects,
            'filter',
            return_value=MagicMock(
                values_list=MagicMock(return_value=[]),
            ),
        ):
            entries = ledger_views._valid_customer_advance_entries(
                customer,
                [orphan],
            )

        self.assertEqual(entries, [])

    def test_customer_ledger_debit_uses_discounted_invoice_total(self):
        request = RequestFactory().get(
            '/ledger/customer/1/',
            {'start_date': '2026-04-01', 'end_date': '2027-03-31'},
        )
        request.user = MagicMock(is_authenticated=True)
        customer = MagicMock(customer_name='Test Customer')
        sale = MagicMock(
            sales_invoice_date=date(2026, 6, 1),
            sales_invoice_no='SI-100',
            sales_invoice_total=675,
        )

        customer_qs = MagicMock()
        customer_qs.order_by.return_value = []
        sales_qs = MagicMock()
        sales_qs.order_by.return_value = sales_qs
        sales_qs.filter.return_value = [sale]
        payments_qs = MagicMock()
        payments_qs.order_by.return_value = payments_qs
        payments_qs.filter.return_value = []
        returns_qs = MagicMock()
        returns_qs.order_by.return_value = returns_qs
        returns_qs.filter.return_value = returns_qs
        returns_qs.__iter__.return_value = iter([])
        advance_entries_qs = MagicMock()
        advance_entries_qs.order_by.return_value = advance_entries_qs
        advance_entries_qs.filter.return_value = []

        with patch.object(ledger_views.CustomerMaster.objects, 'all', return_value=customer_qs), \
             patch.object(ledger_views, 'get_object_or_404', return_value=customer), \
             patch.object(ledger_views.SalesInvoiceMaster.objects, 'filter', return_value=sales_qs), \
             patch.object(ledger_views.SalesInvoicePaid.objects, 'filter', return_value=payments_qs), \
             patch.object(ledger_views.ReturnSalesInvoiceMaster.objects, 'filter', return_value=returns_qs), \
             patch.object(ledger_views.AdvanceLedger.objects, 'filter', return_value=advance_entries_qs), \
             patch.object(ledger_views.CustomerAdvance.objects, 'filter', return_value=[]), \
             patch.object(ledger_views, '_customer_refund_rows', return_value=[]), \
             patch.object(ledger_views, '_customer_opening_balance', return_value=0), \
             patch.object(ledger_views.Pharmacy_Details.objects, 'first', return_value=None), \
             patch.object(ledger_views, 'render', return_value=object()) as render:
            ledger_views.customer_ledger.__wrapped__(request, customer_id=1)

        context = render.call_args.args[2]
        self.assertEqual(context['transactions'][0]['debit'], 675)
        self.assertEqual(context['total_debit'], 675)
        self.assertEqual(context['closing_balance'], 675)

    def test_customer_ledger_includes_sales_return_as_credit_in_selected_financial_year(self):
        request = RequestFactory().get('/ledger/customer/1/')
        request.session = {'selected_year': 2024}
        request.user = MagicMock(is_authenticated=True)
        customer = MagicMock(customer_name='Test Customer')
        sale = MagicMock(
            sales_invoice_date=date(2024, 6, 1),
            sales_invoice_no='SI-UNPAID',
            sales_invoice_total=675,
        )
        sales_return = MagicMock(
            return_sales_invoice_date=date(2024, 6, 2),
            return_sales_invoice_no='SR-20240602-0001',
            return_sales_invoice_total=125,
        )
        sales_refund = (
            date(2024, 6, 3),
            sales_return,
            50,
        )

        customer_qs = MagicMock()
        customer_qs.order_by.return_value = []
        sales_qs = MagicMock()
        sales_qs.order_by.return_value = sales_qs
        sales_qs.filter.return_value = [sale]
        payments_qs = MagicMock()
        payments_qs.order_by.return_value = payments_qs
        payments_qs.filter.return_value = []
        returns_qs = MagicMock()
        returns_qs.order_by.return_value = returns_qs
        returns_qs.filter.return_value = returns_qs
        returns_qs.__iter__.return_value = iter([sales_return])
        advance_entries_qs = MagicMock()
        advance_entries_qs.order_by.return_value = advance_entries_qs
        advance_entries_qs.filter.return_value = []

        with patch.object(ledger_views.CustomerMaster.objects, 'all', return_value=customer_qs), \
             patch.object(ledger_views, 'get_object_or_404', return_value=customer), \
             patch.object(ledger_views.SalesInvoiceMaster.objects, 'filter', return_value=sales_qs), \
             patch.object(ledger_views.SalesInvoicePaid.objects, 'filter', return_value=payments_qs), \
             patch.object(ledger_views.ReturnSalesInvoiceMaster.objects, 'filter', return_value=returns_qs), \
             patch.object(ledger_views.AdvanceLedger.objects, 'filter', return_value=advance_entries_qs), \
             patch.object(ledger_views.CustomerAdvance.objects, 'filter', return_value=[]), \
             patch.object(ledger_views, '_customer_refund_rows', return_value=[sales_refund]), \
             patch.object(ledger_views, '_customer_opening_balance', return_value=145), \
             patch.object(ledger_views.Pharmacy_Details.objects, 'first', return_value=None), \
             patch.object(ledger_views, 'render', return_value=object()) as render:
            ledger_views.customer_ledger.__wrapped__(request, customer_id=1)

        context = render.call_args.args[2]
        self.assertEqual(context['start_date'], '2024-04-01')
        self.assertEqual(context['end_date'], '2025-03-31')
        self.assertEqual(len(context['transactions']), 3)
        self.assertEqual(context['transactions'][0]['type'], 'Sales Invoice')
        self.assertEqual(context['transactions'][0]['reference'], 'SI-UNPAID')
        self.assertEqual(context['transactions'][0]['debit'], 675)
        self.assertEqual(context['transactions'][0]['credit'], 0)
        self.assertEqual(context['transactions'][1]['type'], 'Sales Return Credit Note')
        self.assertEqual(context['transactions'][1]['reference'], 'SR-20240602-0001')
        self.assertEqual(context['transactions'][1]['debit'], 0)
        self.assertEqual(context['transactions'][1]['credit'], 125)
        self.assertIs(context['transactions'][1]['return_obj'], sales_return)
        self.assertEqual(context['transactions'][2]['type'], 'Sales Return Refund')
        self.assertEqual(context['transactions'][2]['debit'], 50)
        self.assertEqual(context['transactions'][2]['credit'], 0)
        self.assertEqual(context['opening_balance'], 145)
        self.assertEqual(context['transactions'][0]['balance'], 820)
        self.assertEqual(context['transactions'][1]['balance'], 695)
        self.assertEqual(context['transactions'][2]['balance'], 745)
        self.assertEqual(context['closing_balance'], 745)
        self.assertEqual(context['total_debit'], 725)
        self.assertEqual(context['total_credit'], 125)


class CustomerSalesSettlementTests(TestCase):
    def setUp(self):
        self.customer = models.CustomerMaster.objects.create(
            customer_name='Settlement Customer',
        )
        self.product = models.ProductMaster.objects.create(
            product_name='Settlement Product',
            product_company='MedicVista',
            product_packing='1x10',
            product_salt='Test',
            product_category='medicine',
            product_hsn='0000',
            product_hsn_percent='0',
        )
        self.invoice = models.SalesInvoiceMaster.objects.create(
            sales_invoice_no='SI-SETTLE-1',
            sales_invoice_date=date(2026, 6, 1),
            customerid=self.customer,
        )
        models.SalesMaster.objects.bulk_create([
            models.SalesMaster(
                sales_invoice_no=self.invoice,
                customerid=self.customer,
                productid=self.product,
                product_name=self.product.product_name,
                product_company=self.product.product_company,
                product_packing=self.product.product_packing,
                product_batch_no='B-1',
                product_expiry='12-2027',
                sale_rate=100,
                sale_quantity=1,
                sale_total_amount=100,
            )
        ])
        self.return_invoice = models.ReturnSalesInvoiceMaster.objects.create(
            return_sales_invoice_no='SR-SETTLE-1',
            return_sales_invoice_date=date(2026, 6, 2),
            return_sales_customerid=self.customer,
            return_sales_invoice_total=60,
            return_sales_invoice_paid=20,
            credit_note_issued=True,
        )

    def test_return_credit_and_advance_reduce_invoice_and_ledger_balances(self):
        advance = models.CustomerAdvance.objects.create(
            customer=self.customer,
            amount=20,
            receipt_date=date(2026, 6, 1),
            receipt_mode='cash',
            reference_no='ADV-20',
        )
        models.AdvanceLedger.objects.create(
            party_type='customer',
            customer=self.customer,
            entry_type='advance_in',
            amount=20,
            entry_date=date(2026, 6, 1),
            narration='Customer advance received',
        )
        return_credits = customer_settlement.customer_return_credit_balances(
            self.customer
        )
        self.assertEqual(return_credits[0][1], Decimal('40.00'))

        applied_credit = customer_settlement.apply_customer_return_credit(
            self.invoice,
            Decimal('40.00'),
            return_credits,
        )
        applied_advance = customer_settlement.apply_customer_advance(
            self.invoice,
            Decimal(str(self.invoice.balance_due)),
        )

        self.invoice.refresh_from_db()
        advance.refresh_from_db()
        self.assertEqual(applied_credit, Decimal('40.00'))
        self.assertEqual(applied_advance, Decimal('20.00'))
        self.assertEqual(advance.amount, 0)
        self.assertEqual(self.invoice.sales_invoice_paid, 20)
        self.assertEqual(self.invoice.return_credit_adjusted, 40)
        self.assertEqual(self.invoice.balance_due, 40)
        self.assertEqual(
            models.SalesInvoicePaid.objects.get(
                sales_ip_invoice_no=self.invoice
            ).sales_payment_mode,
            'Customer Advance',
        )
        self.assertEqual(
            models.SalesInvoicePaid.objects.get(
                sales_ip_invoice_no=self.invoice
            ).customer_advance,
            advance,
        )

        transactions = ledger_views._customer_ledger_transactions(
            self.customer,
            date(2026, 4, 1),
            date(2027, 3, 31),
        )
        ledger_balance = sum(
            transaction['debit'] - transaction['credit']
            for transaction in transactions
        )
        self.assertEqual(ledger_balance, 40)

    def test_editing_invoice_to_cash_preserves_advance_and_applied_return_credit(self):
        models.SalesReturnCreditAdjustment.objects.create(
            sales_invoice=self.invoice,
            return_invoice=self.return_invoice,
            amount=30,
            adjustment_date=date(2026, 6, 2),
        )
        models.SalesInvoicePaid.objects.create(
            sales_ip_invoice_no=self.invoice,
            sales_payment_date=date(2026, 6, 1),
            sales_payment_amount=20,
            sales_payment_mode='Cash',
            sales_payment_ref_no='',
        )
        models.SalesInvoicePaid.objects.create(
            sales_ip_invoice_no=self.invoice,
            sales_payment_date=date(2026, 6, 2),
            sales_payment_amount=10,
            sales_payment_mode='Customer Advance',
            sales_payment_ref_no='ADV-10',
        )

        views._apply_sales_invoice_edit_settlements(self.invoice, 'cash')

        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.sales_invoice_paid, 70)
        self.assertEqual(self.invoice.return_credit_adjusted, 30)
        self.assertEqual(self.invoice.balance_due, 0)
        self.assertEqual(
            models.SalesInvoicePaid.objects.filter(
                sales_ip_invoice_no=self.invoice,
                sales_payment_mode='Customer Advance',
            ).count(),
            1,
        )
        self.assertEqual(
            models.SalesInvoicePaid.objects.get(
                sales_ip_invoice_no=self.invoice,
                sales_payment_mode='Cash',
                sales_payment_ref_no='',
            ).sales_payment_amount,
            60,
        )

    def test_editing_invoice_applies_return_credit_and_advance_before_cash(self):
        advance = models.CustomerAdvance.objects.create(
            customer=self.customer,
            amount=20,
            receipt_date=date(2026, 6, 1),
            reference_no='ADV-EDIT',
        )

        with transaction.atomic():
            views._apply_sales_invoice_edit_settlements(
                self.invoice,
                'cash',
                apply_return_credit=True,
                apply_customer_advance=True,
            )

        self.invoice.refresh_from_db()
        advance.refresh_from_db()
        self.assertEqual(self.invoice.return_credit_adjusted, 40)
        self.assertEqual(self.invoice.sales_invoice_paid, 60)
        self.assertEqual(self.invoice.balance_due, 0)
        self.assertEqual(advance.amount, 0)
        self.assertEqual(
            models.SalesInvoicePaid.objects.get(
                sales_ip_invoice_no=self.invoice,
                sales_payment_mode='Cash',
            ).sales_payment_amount,
            40,
        )
        self.assertEqual(
            models.SalesInvoicePaid.objects.get(
                sales_ip_invoice_no=self.invoice,
                sales_payment_mode='Customer Advance',
            ).sales_payment_amount,
            20,
        )

    def test_deleting_customer_advance_application_restores_advance(self):
        advance = models.CustomerAdvance.objects.create(
            customer=self.customer,
            amount=0,
            receipt_date=date(2026, 6, 1),
            receipt_mode='cash',
            reference_no='ADV-RESTORE',
        )
        payment = models.SalesInvoicePaid.objects.create(
            sales_ip_invoice_no=self.invoice,
            customer_advance=advance,
            sales_payment_date=date(2026, 6, 2),
            sales_payment_amount=25,
            sales_payment_mode='Customer Advance',
            sales_payment_ref_no='ADV-RESTORE',
        )
        adjustment = models.AdvanceLedger.objects.create(
            party_type='customer',
            customer=self.customer,
            entry_type='adjusted',
            amount=25,
            entry_date=date(2026, 6, 2),
            invoice_ref=self.invoice.sales_invoice_no,
        )
        request = RequestFactory().post('/sales/payment/delete/')
        request.user = SimpleNamespace(is_authenticated=True)

        with patch.object(views.messages, 'success'), patch.object(
            views, 'redirect', return_value=object()
        ):
            views.delete_sales_payment.__wrapped__(
                request,
                invoice_id=self.invoice.sales_invoice_no,
                payment_id=payment.sales_payment_id,
            )

        advance.refresh_from_db()
        self.invoice.refresh_from_db()
        self.assertEqual(advance.amount, 25)
        self.assertEqual(self.invoice.sales_invoice_paid, 0)
        self.assertFalse(
            models.AdvanceLedger.objects.filter(pk=adjustment.pk).exists()
        )
        self.assertFalse(
            models.SalesInvoicePaid.objects.filter(
                pk=payment.sales_payment_id
            ).exists()
        )

    def test_customer_advance_page_is_admin_only_and_sorted_by_date(self):
        older = models.CustomerAdvance.objects.create(
            customer=self.customer,
            amount=10,
            receipt_date=date(2026, 6, 1),
        )
        newer = models.CustomerAdvance.objects.create(
            customer=self.customer,
            amount=15,
            receipt_date=date(2026, 6, 4),
        )
        request = RequestFactory().get('/customeradv/')
        request.user = SimpleNamespace(user_type='admin')

        with patch.object(
            unified_payment_view, 'render', return_value=object()
        ) as render:
            unified_payment_view.customer_adv.__wrapped__(request)

        rows = render.call_args.args[2]['advance_rows']
        self.assertEqual(
            [row['advance'].pk for row in rows],
            [newer.pk, older.pk],
        )

    def test_customer_advance_history_shows_fy_invoice_applications(self):
        advance = models.CustomerAdvance.objects.create(
            customer=self.customer,
            amount=0,
            receipt_date=date(2026, 6, 1),
            reference_no='CUSTOMER-ADV-HISTORY',
        )
        payment = models.SalesInvoicePaid.objects.create(
            sales_ip_invoice_no=self.invoice,
            customer_advance=advance,
            sales_payment_date=date(2026, 6, 2),
            sales_payment_amount=25,
            sales_payment_mode='Customer Advance',
            sales_payment_ref_no='CUSTOMER-ADV-HISTORY',
        )
        models.AdvanceLedger.objects.create(
            party_type='customer',
            customer=self.customer,
            customer_advance=advance,
            entry_type='advance_in',
            amount=25,
            entry_date=date(2026, 6, 1),
        )
        models.AdvanceLedger.objects.create(
            party_type='customer',
            customer=self.customer,
            customer_advance=advance,
            invoice_payment=payment,
            entry_type='adjusted',
            amount=25,
            entry_date=date(2026, 6, 2),
            invoice_ref=self.invoice.sales_invoice_no,
        )
        request = RequestFactory().get(
            '/customeradv/', {'mode': 'fy', 'fy': '2026'}
        )
        request.user = SimpleNamespace(user_type='admin')

        with patch.object(
            unified_payment_view, 'render', return_value=object()
        ) as render:
            unified_payment_view.customer_adv.__wrapped__(request)

        context = render.call_args.args[2]
        self.assertEqual(context['history_total'], 2)
        application = context['history_page'].object_list[0]
        self.assertEqual(application['transaction'], 'Applied to invoice')
        self.assertEqual(application['invoice'], self.invoice)
        self.assertEqual(application['invoice_number'], self.invoice.sales_invoice_no)

    def test_customer_advance_history_includes_non_advance_invoice_payments(self):
        models.SalesInvoicePaid.objects.create(
            sales_ip_invoice_no=self.invoice,
            sales_payment_date=date(2026, 6, 3),
            sales_payment_amount=35,
            sales_payment_mode='Cash',
            sales_payment_ref_no='CASH-RECEIPT-1',
        )
        request = RequestFactory().get('/customeradv/', {'mode': 'all'})
        request.user = SimpleNamespace(user_type='admin')

        with patch.object(
            unified_payment_view, 'render', return_value=object()
        ) as render:
            unified_payment_view.customer_adv.__wrapped__(request)

        context = render.call_args.args[2]
        self.assertEqual(context['history_total'], 1)
        row = context['history_page'].object_list[0]
        self.assertEqual(row['transaction'], 'Invoice payment')
        self.assertEqual(row['mode'], 'Cash')
        self.assertEqual(row['amount'], Decimal('35'))
        self.assertEqual(row['invoice'], self.invoice)
        self.assertEqual(row['invoice_number'], self.invoice.sales_invoice_no)

    def test_deleting_customer_advance_reverses_linked_invoice_payment(self):
        advance = models.CustomerAdvance.objects.create(
            customer=self.customer,
            amount=0,
            receipt_date=date(2026, 6, 1),
            reference_no='CUSTOMER-ADV-DELETE',
        )
        payment = models.SalesInvoicePaid.objects.create(
            sales_ip_invoice_no=self.invoice,
            customer_advance=advance,
            sales_payment_date=date(2026, 6, 2),
            sales_payment_amount=30,
            sales_payment_mode='Customer Advance',
            sales_payment_ref_no=advance.reference_no,
        )
        source_entry = models.AdvanceLedger.objects.create(
            party_type='customer',
            customer=self.customer,
            entry_type='advance_in',
            amount=30,
            entry_date=date(2026, 6, 1),
        )
        adjustment_entry = models.AdvanceLedger.objects.create(
            party_type='customer',
            customer=self.customer,
            entry_type='adjusted',
            amount=30,
            entry_date=date(2026, 6, 2),
            invoice_ref=self.invoice.sales_invoice_no,
        )
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.sales_invoice_paid, 30)

        request = RequestFactory().post(
            f'/customeradv/{advance.pk}/delete/'
        )
        request.user = SimpleNamespace(user_type='admin')
        with patch.object(
            unified_payment_view.messages, 'success'
        ), patch.object(
            unified_payment_view, 'redirect', return_value=object()
        ):
            unified_payment_view.delete_customer_advance.__wrapped__(
                request, advance_id=advance.pk
            )

        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.sales_invoice_paid, 0)
        self.assertFalse(
            models.CustomerAdvance.objects.filter(pk=advance.pk).exists()
        )
        self.assertFalse(
            models.SalesInvoicePaid.objects.filter(
                pk=payment.sales_payment_id
            ).exists()
        )
        self.assertFalse(
            models.AdvanceLedger.objects.filter(
                pk__in=[source_entry.pk, adjustment_entry.pk]
            ).exists()
        )

    def test_non_admin_cannot_delete_customer_advance(self):
        advance = models.CustomerAdvance.objects.create(
            customer=self.customer,
            amount=10,
        )
        request = RequestFactory().post(
            f'/customeradv/{advance.pk}/delete/'
        )
        request.user = SimpleNamespace(user_type='staff')

        with patch.object(
            unified_payment_view.messages, 'error'
        ), patch.object(
            unified_payment_view, 'redirect', return_value=object()
        ):
            unified_payment_view.delete_customer_advance.__wrapped__(
                request, advance_id=advance.pk
            )

        self.assertTrue(
            models.CustomerAdvance.objects.filter(pk=advance.pk).exists()
        )


class SalesInvoiceLineCountTests(SimpleTestCase):
    def test_counts_distinct_products_separately_from_batch_lines(self):
        sales = [
            MagicMock(productid_id=255),
            MagicMock(productid_id=45),
            MagicMock(productid_id=254),
            MagicMock(productid_id=254),
            MagicMock(productid_id=254),
        ]

        self.assertEqual(views._sales_line_counts(sales), (5, 3))


class SupplierAdvanceInvoiceDeletionTests(TestCase):
    def setUp(self):
        self.supplier = models.SupplierMaster.objects.create(
            supplier_name='Advance Delete Supplier',
            supplier_mobile='9000000000',
        )
        self.invoice = models.InvoiceMaster.objects.create(
            invoice_no='PI-DELETE-1',
            invoice_date=date(2026, 6, 1),
            invoice_financial_year='2026-27',
            supplierid=self.supplier,
            transport_charges=0,
            invoice_total=100,
        )

    def test_deleting_invoice_restores_applied_advance_and_removes_application(self):
        advance = models.SupplierAdvance.objects.create(
            supplier=self.supplier,
            amount=3,
            reference_no='ADV-1',
            narration='Existing supplier advance',
        )
        payment = models.InvoicePaid.objects.create(
            ip_invoiceid=self.invoice,
            payment_date=date(2026, 6, 2),
            payment_amount=7,
            payment_mode='Supplier Advance',
            payment_ref_no='ADV-1',
            supplier_advance=advance,
        )
        models.AdvanceLedger.objects.create(
            party_type='supplier',
            supplier=self.supplier,
            supplier_advance=advance,
            invoice_payment=payment,
            entry_type='adjusted',
            amount=7,
            entry_date=date(2026, 6, 2),
            invoice_ref=self.invoice.invoice_no,
        )

        with transaction.atomic():
            views._restore_advance_payments_before_invoice_delete(self.invoice)
            self.invoice.delete()

        advance.refresh_from_db()
        self.assertEqual(advance.amount, 10)
        self.assertFalse(models.InvoicePaid.objects.filter(payment_id=payment.payment_id).exists())
        self.assertFalse(models.AdvanceLedger.objects.filter(invoice_payment=payment).exists())

    def test_source_invoice_cannot_be_deleted_after_its_advance_was_used(self):
        advance = models.SupplierAdvance.objects.create(
            supplier=self.supplier,
            origin_invoice=self.invoice,
            amount=0,
            reference_no='ADV-2',
            narration='Advance from this invoice',
        )
        target_invoice = models.InvoiceMaster.objects.create(
            invoice_no='PI-DELETE-2',
            invoice_date=date(2026, 6, 3),
            invoice_financial_year='2026-27',
            supplierid=self.supplier,
            transport_charges=0,
            invoice_total=100,
        )
        models.InvoicePaid.objects.create(
            ip_invoiceid=target_invoice,
            payment_date=date(2026, 6, 3),
            payment_amount=10,
            payment_mode='Supplier Advance',
            payment_ref_no='ADV-2',
            supplier_advance=advance,
        )

        with self.assertRaisesRegex(ValueError, 'applied to another invoice'):
            views._restore_advance_payments_before_invoice_delete(self.invoice)

        self.assertTrue(models.InvoiceMaster.objects.filter(pk=self.invoice.pk).exists())
        self.assertTrue(models.SupplierAdvance.objects.filter(pk=advance.pk).exists())

    def test_deleting_source_invoice_removes_its_unused_advance(self):
        advance = models.SupplierAdvance.objects.create(
            supplier=self.supplier,
            origin_invoice=self.invoice,
            amount=15,
            reference_no='ADV-3',
            narration='Advance from this invoice',
        )
        ledger_entry = models.AdvanceLedger.objects.create(
            party_type='supplier',
            supplier=self.supplier,
            supplier_advance=advance,
            entry_type='advance_in',
            amount=15,
            entry_date=date(2026, 6, 1),
            invoice_ref=self.invoice.invoice_no,
        )

        with transaction.atomic():
            views._restore_advance_payments_before_invoice_delete(self.invoice)
            self.invoice.delete()

        self.assertFalse(models.SupplierAdvance.objects.filter(pk=advance.pk).exists())
        self.assertFalse(models.AdvanceLedger.objects.filter(pk=ledger_entry.pk).exists())

    def test_selected_advance_amount_is_capped_and_reflected_in_invoice_payment(self):
        advance = models.SupplierAdvance.objects.create(
            supplier=self.supplier,
            amount=70,
            reference_no='ADV-4',
        )

        message = combined_invoice_view._auto_adjust_advance(
            self.invoice,
            Decimal('30.00'),
        )

        advance.refresh_from_db()
        self.invoice.refresh_from_db()
        self.assertEqual(advance.amount, 40)
        self.assertEqual(self.invoice.invoice_paid, 30)
        self.assertEqual(self.invoice.balance_due, 70)
        self.assertIn('30', message)

    def test_supplier_credit_api_returns_available_advance(self):
        models.SupplierAdvance.objects.create(
            supplier=self.supplier,
            amount=45.5,
            reference_no='ADV-5',
        )
        request = RequestFactory().get(
            '/api/supplier-return-credit/',
            {'supplier_id': self.supplier.pk},
        )

        response = combined_invoice_view.get_supplier_return_credit.__wrapped__(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            json.loads(response.content)['available_supplier_advance'],
            '45.50',
        )

    def test_supplier_advance_page_is_admin_only_and_sorted_by_date(self):
        older = models.SupplierAdvance.objects.create(
            supplier=self.supplier,
            amount=10,
            payment_date=date(2026, 6, 1),
        )
        newer = models.SupplierAdvance.objects.create(
            supplier=self.supplier,
            amount=15,
            payment_date=date(2026, 6, 4),
        )
        request = RequestFactory().get('/supplieradv/')
        request.user = SimpleNamespace(user_type='admin')

        with patch.object(
            unified_payment_view, 'render', return_value=object()
        ) as render:
            unified_payment_view.supplier_adv.__wrapped__(request)

        rows = render.call_args.args[2]['advance_rows']
        self.assertEqual(
            [row['advance'].pk for row in rows],
            [newer.pk, older.pk],
        )

    def test_supplier_advance_history_filters_by_fy_and_links_invoice_payment(self):
        advance = models.SupplierAdvance.objects.create(
            supplier=self.supplier,
            amount=30,
            payment_date=date(2025, 3, 31),
            reference_no='ADV-HISTORY',
        )
        models.AdvanceLedger.objects.create(
            party_type='supplier',
            supplier=self.supplier,
            supplier_advance=advance,
            entry_type='advance_in',
            amount=40,
            entry_date=date(2025, 3, 31),
        )
        payment = models.InvoicePaid.objects.create(
            ip_invoiceid=self.invoice,
            supplier_advance=advance,
            payment_date=date(2026, 6, 2),
            payment_amount=10,
            payment_mode='Supplier Advance',
            payment_ref_no='ADV-HISTORY',
        )
        models.AdvanceLedger.objects.create(
            party_type='supplier',
            supplier=self.supplier,
            supplier_advance=advance,
            invoice_payment=payment,
            entry_type='adjusted',
            amount=10,
            entry_date=date(2026, 6, 2),
            invoice_ref=self.invoice.invoice_no,
        )
        request = RequestFactory().get(
            '/supplieradv/', {'mode': 'fy', 'fy': '2026'}
        )
        request.user = SimpleNamespace(user_type='admin')

        with patch.object(
            unified_payment_view, 'render', return_value=object()
        ) as render:
            unified_payment_view.supplier_adv.__wrapped__(request)

        context = render.call_args.args[2]
        self.assertEqual(context['history_total'], 1)
        row = context['history_page'].object_list[0]
        self.assertEqual(row['transaction'], 'Applied to invoice')
        self.assertEqual(row['invoice'], self.invoice)
        self.assertEqual(row['invoice_number'], self.invoice.invoice_no)

    def test_supplier_advance_history_paginates_at_fifteen_entries(self):
        models.SupplierAdvance.objects.bulk_create([
            models.SupplierAdvance(
                supplier=self.supplier,
                amount=10,
                payment_date=date(2026, 6, day),
            )
            for day in range(1, 17)
        ])
        request = RequestFactory().get('/supplieradv/', {'mode': 'all'})
        request.user = SimpleNamespace(user_type='admin')

        with patch.object(
            unified_payment_view, 'render', return_value=object()
        ) as render:
            unified_payment_view.supplier_adv.__wrapped__(request)

        page = render.call_args.args[2]['history_page']
        self.assertEqual(len(page.object_list), 15)
        self.assertEqual(page.paginator.num_pages, 2)

    def test_supplier_advance_history_includes_non_advance_invoice_payments(self):
        models.InvoicePaid.objects.create(
            ip_invoiceid=self.invoice,
            payment_date=date(2026, 6, 3),
            payment_amount=45,
            payment_mode='Cash',
            payment_ref_no='CASH-PAYMENT-1',
        )
        request = RequestFactory().get('/supplieradv/', {'mode': 'all'})
        request.user = SimpleNamespace(user_type='admin')

        with patch.object(
            unified_payment_view, 'render', return_value=object()
        ) as render:
            unified_payment_view.supplier_adv.__wrapped__(request)

        context = render.call_args.args[2]
        self.assertEqual(context['history_total'], 1)
        row = context['history_page'].object_list[0]
        self.assertEqual(row['transaction'], 'Invoice payment')
        self.assertEqual(row['mode'], 'Cash')
        self.assertEqual(row['amount'], Decimal('45'))
        self.assertEqual(row['invoice'], self.invoice)
        self.assertEqual(row['invoice_number'], self.invoice.invoice_no)

    def test_deleting_supplier_advance_reverses_linked_invoice_payment(self):
        advance = models.SupplierAdvance.objects.create(
            supplier=self.supplier,
            amount=0,
            payment_date=date(2026, 6, 1),
            reference_no='ADV-DELETE',
        )
        payment = models.InvoicePaid.objects.create(
            ip_invoiceid=self.invoice,
            payment_date=date(2026, 6, 2),
            payment_amount=30,
            payment_mode='Supplier Advance',
            payment_ref_no='ADV-DELETE',
            supplier_advance=advance,
        )
        models.AdvanceLedger.objects.create(
            party_type='supplier',
            supplier=self.supplier,
            supplier_advance=advance,
            invoice_payment=payment,
            entry_type='adjusted',
            amount=30,
            entry_date=date(2026, 6, 2),
            invoice_ref=self.invoice.invoice_no,
        )
        models.AdvanceLedger.objects.create(
            party_type='supplier',
            supplier=self.supplier,
            supplier_advance=advance,
            entry_type='advance_in',
            amount=30,
            entry_date=date(2026, 6, 1),
            narration='Advance payment',
        )
        legacy_source_entry = models.AdvanceLedger.objects.create(
            party_type='supplier',
            supplier=self.supplier,
            entry_type='advance_in',
            amount=30,
            entry_date=date(2026, 6, 1),
            narration='Advance received',
        )
        self.invoice.invoice_paid = 30
        self.invoice.save(update_fields=['invoice_paid'])
        request = RequestFactory().post(f'/supplieradv/{advance.pk}/delete/')
        request.user = SimpleNamespace(user_type='admin')

        with patch.object(
            unified_payment_view.messages, 'success'
        ), patch.object(
            unified_payment_view, 'redirect', return_value=object()
        ):
            unified_payment_view.delete_supplier_advance.__wrapped__(
                request, advance_id=advance.pk
            )

        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.invoice_paid, 0)
        self.assertEqual(self.invoice.payment_status, 'pending')
        self.assertFalse(models.SupplierAdvance.objects.filter(pk=advance.pk).exists())
        self.assertFalse(models.InvoicePaid.objects.filter(pk=payment.pk).exists())
        self.assertFalse(
            models.AdvanceLedger.objects.filter(pk=legacy_source_entry.pk).exists()
        )

    def test_non_admin_cannot_delete_supplier_advance(self):
        advance = models.SupplierAdvance.objects.create(
            supplier=self.supplier,
            amount=10,
        )
        request = RequestFactory().post(f'/supplieradv/{advance.pk}/delete/')
        request.user = SimpleNamespace(user_type='staff')

        with patch.object(
            unified_payment_view.messages, 'error'
        ), patch.object(
            unified_payment_view, 'redirect', return_value=object()
        ):
            unified_payment_view.delete_supplier_advance.__wrapped__(
                request, advance_id=advance.pk
            )

        self.assertTrue(models.SupplierAdvance.objects.filter(pk=advance.pk).exists())

    def test_edit_settlement_applies_new_credit_advance_then_recalculates_cash(self):
        return_invoice = models.ReturnInvoiceMaster.objects.create(
            returninvoiceid='PR-EDIT-1',
            returninvoice_date=date(2026, 6, 2),
            returnsupplierid=self.supplier,
            returninvoice_total=20,
            credit_note_issued=True,
        )
        advance = models.SupplierAdvance.objects.create(
            supplier=self.supplier,
            amount=30,
            payment_date=date(2026, 6, 1),
            reference_no='ADV-EDIT',
        )
        models.InvoicePaid.objects.create(
            ip_invoiceid=self.invoice,
            payment_date=date(2026, 6, 1),
            payment_amount=50,
            payment_mode='Cash',
            payment_ref_no='',
        )
        models.ReturnCreditAdjustment.objects.create(
            purchase_invoice=self.invoice,
            return_invoice=return_invoice,
            amount=10,
            adjustment_date=date(2026, 6, 2),
        )

        views._apply_invoice_edit_settlements(
            self.invoice,
            'cash',
            apply_return_credit=True,
            apply_supplier_advance=True,
        )

        self.invoice.refresh_from_db()
        advance.refresh_from_db()
        self.assertEqual(self.invoice.invoice_total, 100)
        self.assertEqual(self.invoice.invoice_paid, 80)
        self.assertEqual(self.invoice.return_credit_adjusted, 20)
        self.assertEqual(self.invoice.balance_due, 0)
        self.assertEqual(advance.amount, 0)
        self.assertEqual(
            models.InvoicePaid.objects.filter(
                ip_invoiceid=self.invoice,
                payment_mode__iexact='Cash',
                payment_ref_no='',
            ).get().payment_amount,
            50,
        )
        self.assertEqual(
            models.InvoicePaid.objects.filter(
                ip_invoiceid=self.invoice,
                payment_mode__iexact='Supplier Advance',
            ).get().payment_amount,
            30,
        )
        allocation = models.ReturnCreditAdjustment.objects.filter(
            purchase_invoice=self.invoice,
            return_invoice=return_invoice,
        )
        self.assertEqual(allocation.count(), 1)
        self.assertEqual(allocation.get().amount, 20)

    def test_editing_to_credit_removes_initial_cash_but_preserves_new_advance(self):
        advance = models.SupplierAdvance.objects.create(
            supplier=self.supplier,
            amount=30,
            payment_date=date(2026, 6, 1),
            reference_no='ADV-CREDIT',
        )
        models.InvoicePaid.objects.create(
            ip_invoiceid=self.invoice,
            payment_date=date(2026, 6, 1),
            payment_amount=50,
            payment_mode='Cash',
            payment_ref_no='',
        )

        views._apply_invoice_edit_settlements(
            self.invoice,
            'credit',
            apply_supplier_advance=True,
        )

        self.invoice.refresh_from_db()
        advance.refresh_from_db()
        self.assertEqual(self.invoice.invoice_paid, 30)
        self.assertEqual(self.invoice.balance_due, 70)
        self.assertEqual(advance.amount, 0)
        self.assertFalse(
            models.InvoicePaid.objects.filter(
                ip_invoiceid=self.invoice,
                payment_mode__iexact='Cash',
                payment_ref_no='',
            ).exists()
        )

    def test_invoice_detail_provides_existing_settlements_for_edit_dialog(self):
        return_invoice = models.ReturnInvoiceMaster.objects.create(
            returninvoiceid='PR-EDIT-CONTEXT',
            returninvoice_date=date(2026, 6, 2),
            returnsupplierid=self.supplier,
            returninvoice_total=20,
            credit_note_issued=True,
        )
        models.ReturnCreditAdjustment.objects.create(
            purchase_invoice=self.invoice,
            return_invoice=return_invoice,
            amount=20,
            adjustment_date=date(2026, 6, 2),
        )
        models.InvoicePaid.objects.create(
            ip_invoiceid=self.invoice,
            payment_date=date(2026, 6, 1),
            payment_amount=50,
            payment_mode='Cash',
            payment_ref_no='',
        )
        models.InvoicePaid.objects.create(
            ip_invoiceid=self.invoice,
            payment_date=date(2026, 6, 2),
            payment_amount=30,
            payment_mode='Supplier Advance',
        )
        request = RequestFactory().get(f'/invoices/{self.invoice.pk}/')
        request.user = SimpleNamespace(is_authenticated=True)

        with patch.object(views, 'render', return_value=object()) as render:
            views.invoice_detail.__wrapped__(request, pk=self.invoice.pk)

        context = render.call_args.args[2]
        self.assertEqual(context['edit_initial_cash_amount'], 50)
        self.assertEqual(context['edit_supplier_advance_applied'], 30)
        self.assertEqual(context['invoice'].return_credit_adjusted, 20)
        html = get_template('purchases/invoice_detail.html').render(context)
        self.assertIn('id="editApplyReturnCredit"', html)
        self.assertIn('id="editApplySupplierAdvance"', html)
        self.assertIn('data-existing-paid="80.00"', html)


class SupplierLedgerPurchaseTests(SimpleTestCase):
    def test_unpaid_purchase_and_purchase_return_appear_in_selected_financial_year(self):
        request = RequestFactory().get('/ledger/supplier/1/')
        request.session = {'selected_year': 2024}
        request.user = MagicMock(is_authenticated=True)
        supplier = MagicMock(supplier_name='Test Supplier')
        purchase = MagicMock(
            invoice_date=date(2024, 6, 1),
            invoice_no='PI-UNPAID',
            invoice_total=825,
        )
        purchase_return = MagicMock(
            returninvoice_date=date(2024, 6, 2),
            returninvoiceid='PR-20240602-0001',
            returninvoice_total=125,
            returninvoice_paid=50,
            credit_note_issued=True,
            credit_note_amount=75,
            refund_received=0,
        )
        purchase_return_refund = MagicMock(
            pr_payment_date=date(2024, 6, 3),
            pr_payment_amount=50,
            pr_ip_returninvoiceid=purchase_return,
        )

        supplier_qs = MagicMock()
        supplier_qs.order_by.return_value = []
        purchases_qs = MagicMock()
        purchases_qs.order_by.return_value = purchases_qs
        purchases_qs.filter.return_value = [purchase]
        payments_qs = MagicMock()
        payments_qs.order_by.return_value = payments_qs
        payments_qs.filter.return_value = []
        returns_qs = MagicMock()
        returns_qs.select_related.return_value = returns_qs
        returns_qs.prefetch_related.return_value = returns_qs
        returns_qs.filter.return_value = [purchase_return]
        returns_qs.order_by.return_value = returns_qs
        advance_entries_qs = MagicMock()
        advance_entries_qs.order_by.return_value = advance_entries_qs
        advance_entries_qs.filter.return_value = []
        return_refunds_qs = MagicMock()
        return_refunds_qs.order_by.return_value = return_refunds_qs
        return_refunds_qs.filter.return_value = [purchase_return_refund]
        return_refunds_qs.select_related.return_value = return_refunds_qs
        return_refunds_qs.__iter__.return_value = iter([purchase_return_refund])
        advances_qs = MagicMock()
        advances_qs.__iter__ = lambda self: iter([])

        with patch.object(ledger_views.SupplierMaster.objects, 'all', return_value=supplier_qs), \
             patch.object(ledger_views, 'get_object_or_404', return_value=supplier), \
             patch.object(ledger_views.InvoiceMaster.objects, 'filter', return_value=purchases_qs), \
             patch.object(ledger_views.InvoicePaid.objects, 'filter', return_value=payments_qs), \
             patch.object(ledger_views.ReturnInvoiceMaster.objects, 'filter', return_value=returns_qs), \
             patch.object(ledger_views.PurchaseReturnInvoicePaid.objects, 'filter', return_value=return_refunds_qs), \
             patch.object(ledger_views.AdvanceLedger.objects, 'filter', return_value=advance_entries_qs), \
             patch.object(ledger_views.SupplierAdvance.objects, 'filter', return_value=advances_qs), \
             patch.object(ledger_views, '_supplier_opening_balance', return_value=100), \
             patch.object(ledger_views.Pharmacy_Details.objects, 'first', return_value=None), \
             patch.object(ledger_views, 'render', return_value=object()) as render:
            ledger_views.supplier_ledger.__wrapped__(request, supplier_id=1)

        context = render.call_args.args[2]
        self.assertEqual(context['start_date'], '2024-04-01')
        self.assertEqual(context['end_date'], '2025-03-31')
        self.assertEqual(len(context['transactions']), 3)
        self.assertEqual(context['transactions'][0]['type'], 'Purchase Invoice')
        self.assertEqual(context['transactions'][0]['reference'], 'PI-UNPAID')
        self.assertEqual(context['transactions'][0]['debit'], 0)
        self.assertEqual(context['transactions'][0]['credit'], 825)
        self.assertEqual(context['transactions'][1]['type'], 'Purchase Return Debit Note')
        self.assertEqual(context['transactions'][1]['reference'], 'PR-20240602-0001')
        self.assertEqual(context['transactions'][1]['debit'], 75)
        self.assertEqual(context['transactions'][1]['credit'], 0)
        self.assertEqual(context['transactions'][2]['type'], 'Purchase Return Refund')
        self.assertEqual(context['transactions'][2]['debit'], 50)
        self.assertEqual(context['transactions'][2]['credit'], 0)
        self.assertEqual(context['opening_balance'], 100)
        self.assertEqual(context['transactions'][0]['balance'], 925)
        self.assertEqual(context['transactions'][1]['balance'], 850)
        self.assertEqual(context['transactions'][2]['balance'], 800)
        self.assertEqual(context['closing_balance'], 800)
        self.assertEqual(context['total_credit'], 825)
        self.assertEqual(context['total_debit'], 125)


class LedgerOpeningBalanceCalculationTests(SimpleTestCase):
    def test_customer_opening_balance_includes_prior_sales_payments_returns_and_advances_once(self):
        return_invoice = MagicMock(return_sales_invoice_total=50)
        returns = MagicMock()
        returns.__iter__.return_value = iter([return_invoice])
        with patch.object(ledger_views, '_sum_before', side_effect=[1000, 100]), \
             patch.object(ledger_views.ReturnSalesInvoiceMaster.objects, 'filter', return_value=returns), \
             patch.object(ledger_views, '_customer_cash_payment_rows', return_value=[(None, None, 250)]), \
             patch.object(ledger_views, '_customer_refund_rows', return_value=[]):
            opening_balance = ledger_views._customer_opening_balance(
                MagicMock(), '2024-04-01'
            )

        self.assertEqual(opening_balance, 600)

    def test_supplier_opening_balance_includes_prior_purchases_payments_returns_and_advances_once(self):
        supplier_payments = MagicMock()
        supplier_payments.exclude.return_value.aggregate.return_value = {'total': 250}
        return_invoices = MagicMock()
        return_invoices.prefetch_related.return_value = return_invoices
        return_invoices.__iter__.return_value = iter([
            MagicMock(credit_note_amount=50)
        ])
        with patch.object(ledger_views, '_sum_before', side_effect=[1000, 100]), \
             patch.object(ledger_views.InvoicePaid.objects, 'filter', return_value=supplier_payments), \
             patch.object(ledger_views.ReturnInvoiceMaster.objects, 'filter', return_value=return_invoices), \
             patch.object(
                 ledger_views,
                 '_supplier_refund_rows',
                 return_value=[(date(2024, 3, 1), None, 25)],
             ):
            opening_balance = ledger_views._supplier_opening_balance(
                MagicMock(), '2024-04-01'
            )

        self.assertEqual(opening_balance, 575)


class PurchaseInvoiceFinancialYearTests(SimpleTestCase):
    def test_deleting_refunded_or_adjusted_return_reverses_settlements(self):
        request = RequestFactory().post('/purchase-returns/PR-1/delete/')
        request.user = MagicMock(user_type='admin')
        return_invoice = MagicMock(
            returninvoiceid='PR-1',
            returninvoice_paid=25,
        )
        adjustment_qs = MagicMock()
        refund_qs = MagicMock()

        with patch.object(views, 'get_object_or_404', return_value=return_invoice), \
             patch.object(views, 'transaction', MagicMock(atomic=MagicMock(return_value=nullcontext()))), \
             patch.object(views.ReturnCreditAdjustment.objects, 'filter', return_value=adjustment_qs), \
             patch.object(views.PurchaseReturnInvoicePaid.objects, 'filter', return_value=refund_qs), \
             patch.object(views, 'redirect', return_value=object()), \
             patch.object(views.messages, 'success'), \
             patch.object(views.messages, 'error'):
            views.delete_purchase_return.__wrapped__(request, pk='PR-1')

        adjustment_qs.delete.assert_called_once_with()
        refund_qs.delete.assert_called_once_with()
        self.assertEqual(return_invoice.returninvoice_paid, 0)
        return_invoice.save.assert_called_once_with(update_fields=['returninvoice_paid'])
        return_invoice.delete.assert_called_once_with()

    def test_received_only_return_has_no_duplicate_credit_note_debit(self):
        return_invoice = models.ReturnInvoiceMaster(
            returninvoice_total=25,
            returninvoice_paid=25,
            credit_note_issued=False,
        )
        return_invoice._prefetched_objects_cache = {
            'return_payments': [MagicMock(pr_payment_amount=25)],
            'credit_adjustments': [],
        }

        self.assertEqual(return_invoice.credit_note_amount, 0)
        self.assertEqual(return_invoice.payment_status, 'Received')

    def test_return_payment_status_reflects_received_refund(self):
        return_invoice = models.ReturnInvoiceMaster(
            returninvoice_total=100,
            returninvoice_paid=100,
            credit_note_issued=False,
        )
        return_invoice._prefetched_objects_cache = {
            'return_payments': [],
            'credit_adjustments': [],
        }

        self.assertEqual(return_invoice.payment_status, 'Received')
        self.assertEqual(return_invoice.balance_due, 0)

    def test_return_can_split_received_cash_and_credit_note(self):
        return_invoice = models.ReturnInvoiceMaster(
            returninvoice_total=1000,
            returninvoice_paid=600,
            credit_note_issued=True,
        )
        return_invoice._prefetched_objects_cache = {
            'return_payments': [MagicMock(pr_payment_amount=600)],
            'credit_adjustments': [],
        }

        self.assertEqual(return_invoice.refund_received, 600)
        self.assertEqual(return_invoice.balance_due, 400)
        self.assertEqual(
            return_invoice.payment_status,
            'Partially Received / Credit Available',
        )

    def test_return_payment_status_reflects_credit_note_adjustment(self):
        return_invoice = models.ReturnInvoiceMaster(
            returninvoice_total=100,
            returninvoice_paid=0,
            credit_note_issued=True,
        )
        return_invoice._prefetched_objects_cache = {
            'return_payments': [],
            'credit_adjustments': [MagicMock(amount=25)],
        }

        self.assertEqual(return_invoice.payment_status, 'Partially Adjusted')
        self.assertEqual(return_invoice.balance_due, 75)

    def test_return_without_refund_or_credit_note_is_pending(self):
        return_invoice = models.ReturnInvoiceMaster(
            returninvoice_total=100,
            returninvoice_paid=0,
            credit_note_issued=False,
        )
        return_invoice._prefetched_objects_cache = {
            'return_payments': [],
            'credit_adjustments': [],
        }

        self.assertEqual(return_invoice.payment_status, 'Pending')

    def test_return_credit_adjustment_is_visible_as_non_cash_payment_history(self):
        invoice = models.InvoiceMaster(invoice_total=100, invoice_paid=0)
        invoice._prefetched_objects_cache = {
            'applied_return_credits': [MagicMock(amount=25)]
        }

        self.assertEqual(invoice.return_credit_adjusted, 25)
        self.assertEqual(invoice.balance_due, 75)

    def test_cash_payment_is_reduced_by_return_credit_and_advance_payments(self):
        invoice = MagicMock(
            invoice_total=100,
            invoice_paid=20,
            invoice_date=date(2026, 6, 1),
            invoice_no='PUR-102',
        )
        with patch.object(combined_invoice_view.InvoicePaid.objects, 'create') as create_payment:
            applied_amount, excess_amount = combined_invoice_view._record_initial_supplier_payment(
                invoice,
                'Cash',
                Decimal('10.00'),
            )

        self.assertEqual(applied_amount, Decimal('70.00'))
        self.assertEqual(excess_amount, Decimal('0.00'))
        create_payment.assert_called_once_with(
            ip_invoiceid=invoice,
            payment_date=date(2026, 6, 1),
            payment_amount=70.0,
            payment_mode='Cash',
            payment_ref_no='',
        )

    def test_supplier_advance_is_applied_after_return_credit(self):
        invoice = MagicMock(
            supplierid=MagicMock(),
            invoice_total=100,
            invoice_paid=0,
            return_credit_adjusted=20,
            invoice_no='PUR-103',
        )
        advance = MagicMock(amount=90, reference_no='ADV-1')
        advances = MagicMock()
        advances.filter.return_value = advances
        advances.order_by.return_value = [advance]

        with patch.object(
            combined_invoice_view.SupplierAdvance.objects,
            'select_for_update',
            return_value=advances,
        ), patch.object(
            combined_invoice_view.InvoicePaid.objects,
            'create',
        ) as create_payment, patch.object(
            combined_invoice_view.AdvanceLedger.objects,
            'create',
        ) as create_ledger, patch.object(
            combined_invoice_view.transaction,
            'atomic',
            return_value=nullcontext(),
        ):
            message = combined_invoice_view._auto_adjust_advance(invoice)

        create_payment.assert_called_once()
        self.assertEqual(create_payment.call_args.kwargs['payment_amount'], 80.0)
        create_ledger.assert_called_once()
        self.assertEqual(advance.amount, 10.0)
        self.assertIn('80', message)

    def test_return_credit_reduces_invoice_balance_without_counting_as_payment(self):
        invoice = models.InvoiceMaster(invoice_total=100, invoice_paid=40)
        invoice._prefetched_objects_cache = {
            'applied_return_credits': [MagicMock(amount=25)]
        }

        self.assertEqual(invoice.return_credit_adjusted, 25)
        self.assertEqual(invoice.balance_due, 35)

    def test_return_credit_can_fully_settle_invoice(self):
        invoice = models.InvoiceMaster(invoice_total=100, invoice_paid=0)
        invoice._prefetched_objects_cache = {
            'applied_return_credits': [MagicMock(amount=100)]
        }

        self.assertEqual(invoice.balance_due, 0)

    def test_return_credit_updates_invoice_status_without_cash_payment(self):
        invoice = MagicMock(
            balance_due=50,
            invoice_paid=0,
            return_credit_adjusted=50,
        )
        instance = MagicMock(purchase_invoice=invoice)

        signals.update_invoice_status_on_return_credit_save(
            sender=models.ReturnCreditAdjustment,
            instance=instance,
        )

        self.assertEqual(invoice.payment_status, 'partial')
        invoice.save.assert_called_once_with(update_fields=['payment_status'])

    def test_credit_invoice_does_not_record_payment_or_use_submitted_amount(self):
        request = RequestFactory().post(
            '/invoices/add-with-products/',
            {
                'invoice_date': '2026-06-01',
                'products_data': '[]',
                'initial_payment_mode': 'Credit',
                'initial_payment_amount': '40.50',
            },
        )
        request.session = {'selected_year': 2026}
        request.user = MagicMock(is_authenticated=True)
        invoice = MagicMock(
            invoiceid=12,
            invoice_no='PUR-100',
            invoice_date=date(2026, 6, 1),
            invoice_total=100,
            invoice_paid=0,
        )

        class FormStub:
            cleaned_data = {'invoice_date': date(2026, 6, 1)}
            errors = {}

            def is_valid(self):
                return True

            def save(self, commit=False):
                return invoice

        with patch.object(combined_invoice_view, 'InvoiceForm', return_value=FormStub()), \
             patch.object(combined_invoice_view.transaction, 'atomic', return_value=nullcontext()), \
             patch.object(combined_invoice_view.InvoicePaid.objects, 'create') as create_payment, \
             patch.object(combined_invoice_view, '_auto_adjust_advance', return_value='') as adjust_advance, \
             patch.object(combined_invoice_view, 'redirect', return_value=object()), \
             patch.object(combined_invoice_view.messages, 'info'), \
             patch.object(combined_invoice_view.messages, 'success'):
            combined_invoice_view.add_invoice_with_products.__wrapped__(request)

        create_payment.assert_not_called()
        adjust_advance.assert_not_called()

    def test_cash_invoice_records_full_invoice_total_from_form(self):
        request = RequestFactory().post(
            '/invoices/add-with-products/',
            {
                'invoice_date': '2026-06-01',
                'products_data': '[]',
                'initial_payment_mode': 'Cash',
                'initial_payment_amount': '40.50',
            },
        )
        request.session = {'selected_year': 2026}
        request.user = MagicMock(is_authenticated=True)
        invoice = MagicMock(
            invoiceid=12,
            invoice_no='PUR-100',
            invoice_date=date(2026, 6, 1),
            invoice_total=100,
            invoice_paid=0,
        )

        class FormStub:
            cleaned_data = {'invoice_date': date(2026, 6, 1)}
            errors = {}

            def is_valid(self):
                return True

            def save(self, commit=False):
                return invoice

        with patch.object(combined_invoice_view, 'InvoiceForm', return_value=FormStub()), \
             patch.object(combined_invoice_view.transaction, 'atomic', return_value=nullcontext()), \
             patch.object(combined_invoice_view.InvoicePaid.objects, 'create') as create_payment, \
             patch.object(combined_invoice_view, '_auto_adjust_advance', return_value=''), \
             patch.object(combined_invoice_view, 'redirect', return_value=object()), \
             patch.object(combined_invoice_view.messages, 'info'), \
             patch.object(combined_invoice_view.messages, 'success'):
            combined_invoice_view.add_invoice_with_products.__wrapped__(request)

        create_payment.assert_called_once_with(
            ip_invoiceid=invoice,
            payment_date=date(2026, 6, 1),
            payment_amount=100.0,
            payment_mode='Cash',
            payment_ref_no='',
        )

    def test_cash_invoice_records_full_invoice_total(self):
        invoice = MagicMock(
            invoice_total=100,
            invoice_paid=0,
            invoice_date=date(2026, 6, 1),
            invoice_no='PUR-100',
        )
        with patch.object(combined_invoice_view.InvoicePaid.objects, 'create') as create_payment:
            applied_amount, excess_amount = combined_invoice_view._record_initial_supplier_payment(
                invoice,
                'Cash',
            )

        self.assertEqual(applied_amount, Decimal('100.00'))
        self.assertEqual(excess_amount, Decimal('0.00'))
        create_payment.assert_called_once_with(
            ip_invoiceid=invoice,
            payment_date=date(2026, 6, 1),
            payment_amount=100.0,
            payment_mode='Cash',
            payment_ref_no='',
        )

    def test_cash_invoice_records_amount_after_return_credit_adjustment(self):
        invoice = MagicMock(
            invoice_total=100,
            invoice_paid=0,
            invoice_date=date(2026, 6, 1),
            invoice_no='PUR-101',
        )
        with patch.object(combined_invoice_view.InvoicePaid.objects, 'create') as create_payment:
            applied_amount, excess_amount = combined_invoice_view._record_initial_supplier_payment(
                invoice,
                'Cash',
                Decimal('25.00'),
            )

        self.assertEqual(applied_amount, Decimal('75.00'))
        self.assertEqual(excess_amount, Decimal('0.00'))
        create_payment.assert_called_once_with(
            ip_invoiceid=invoice,
            payment_date=date(2026, 6, 1),
            payment_amount=75.0,
            payment_mode='Cash',
            payment_ref_no='',
        )

    def test_return_credit_allocation_is_not_recorded_as_a_cash_payment(self):
        return_invoice = MagicMock(
            pk='PR-20260601-0001',
            returnsupplierid_id=9,
        )
        invoice = MagicMock(
            invoice_total=100,
            invoice_date=date(2026, 6, 2),
            supplierid_id=9,
            supplierid=MagicMock(),
        )
        adjustment_queryset = MagicMock()
        adjustment_queryset.filter.return_value = adjustment_queryset
        adjustment_queryset.first.return_value = None
        with patch.object(
            combined_invoice_view,
            '_supplier_return_credit_balances',
            return_value=[(return_invoice, Decimal('30.00'))],
        ), patch.object(
            combined_invoice_view.ReturnCreditAdjustment.objects,
            'select_for_update',
            return_value=adjustment_queryset,
        ), patch.object(
            combined_invoice_view.ReturnCreditAdjustment.objects,
            'create',
        ) as create_adjustment, patch.object(
            combined_invoice_view.InvoicePaid.objects,
            'create',
        ) as create_payment:
            applied = combined_invoice_view._apply_supplier_return_credit(
                invoice,
                Decimal('30.00'),
            )

        self.assertEqual(applied, Decimal('30.00'))
        create_adjustment.assert_called_once_with(
            purchase_invoice=invoice,
            return_invoice=return_invoice,
            amount=30.0,
            adjustment_date=date(2026, 6, 2),
        )
        create_payment.assert_not_called()

    def test_credit_supplier_invoice_does_not_create_payment(self):
        invoice = MagicMock(
            invoice_total=100,
            invoice_paid=0,
            invoice_date=date(2026, 6, 1),
            invoice_no='PUR-100',
        )
        with patch.object(combined_invoice_view.InvoicePaid.objects, 'create') as create_payment, \
             patch.object(combined_invoice_view.SupplierAdvance.objects, 'create') as create_advance, \
             patch.object(combined_invoice_view.AdvanceLedger.objects, 'create') as create_ledger:
            applied_amount, excess_amount = combined_invoice_view._record_initial_supplier_payment(
                invoice,
                'Credit',
            )

        self.assertEqual(applied_amount, Decimal('0.00'))
        self.assertEqual(excess_amount, Decimal('0.00'))
        create_payment.assert_not_called()
        create_advance.assert_not_called()
        create_ledger.assert_not_called()

    def test_financial_year_starts_in_april_and_changes_in_march(self):
        self.assertEqual(get_financial_year_start(date(2012, 4, 1)), 2012)
        self.assertEqual(get_financial_year_start(date(2013, 3, 31)), 2012)
        self.assertEqual(get_financial_year_start(date(2013, 4, 1)), 2013)

    def test_financial_year_label_is_readable(self):
        self.assertEqual(get_financial_year_label(date(2026, 4, 1)), '2026-27')
        self.assertEqual(get_financial_year_label(date(2026, 3, 31)), '2025-26')

    def test_invoice_save_sets_financial_year_and_updates_it_with_invoice_date(self):
        invoice = models.InvoiceMaster(invoice_date=date(2013, 4, 1))

        with patch.object(models.models.Model, 'save') as save_model:
            invoice.save(update_fields=['invoice_date'])

        self.assertEqual(invoice.invoice_financial_year, '2013-14')
        self.assertEqual(
            save_model.call_args.kwargs['update_fields'],
            {'invoice_date', 'invoice_financial_year'},
        )

    def test_invoice_form_rejects_duplicate_number_within_supplier_fy(self):
        supplier = MagicMock()
        supplier.pk = 101
        form = InvoiceForm()
        form._errors = ErrorDict()
        form.cleaned_data = {
            'invoice_no': '101',
            'supplierid': supplier,
            'invoice_date': date(2013, 3, 31),
        }
        existing_invoices = MagicMock()
        existing_invoices.exists.return_value = True

        with patch.object(
            models.InvoiceMaster.objects,
            'filter',
            return_value=existing_invoices,
        ) as filter_invoices:
            form.clean()

        filter_invoices.assert_called_once_with(
            invoice_no='101',
            supplierid=supplier,
            invoice_financial_year='2012-13',
        )
        self.assertIn('invoice_no', form.errors)

    def test_invoice_form_allows_duplicate_number_in_another_fy(self):
        supplier = MagicMock()
        supplier.pk = 101
        form = InvoiceForm()
        form._errors = ErrorDict()
        form.cleaned_data = {
            'invoice_no': '101',
            'supplierid': supplier,
            'invoice_date': date(2013, 4, 1),
        }
        existing_invoices = MagicMock()
        existing_invoices.exists.return_value = False

        with patch.object(
            models.InvoiceMaster.objects,
            'filter',
            return_value=existing_invoices,
        ) as filter_invoices:
            form.clean()

        filter_invoices.assert_called_once_with(
            invoice_no='101',
            supplierid=supplier,
            invoice_financial_year='2013-14',
        )
        self.assertNotIn('invoice_no', form.errors)


class BackupLogoutTests(SimpleTestCase):
    def test_mysqldump_is_discovered_from_system_path(self):
        with patch.dict('os.environ', {'MYSQLDUMP_PATH': ''}), \
             patch.object(backup_views.shutil, 'which', return_value='/usr/bin/mysqldump'):
            executable = backup_views.get_mysqldump_path()

        self.assertEqual(executable, '/usr/bin/mysqldump')

    def test_mysql_client_is_discovered_from_system_path(self):
        with patch.dict('os.environ', {'MYSQL_PATH': ''}), \
             patch.object(backup_views.shutil, 'which', return_value='/usr/bin/mysql'):
            executable = backup_views.get_mysql_path()

        self.assertEqual(executable, '/usr/bin/mysql')

    def test_mysql_client_does_not_use_windows_path_on_linux(self):
        with patch.dict('os.environ', {'MYSQL_PATH': ''}), \
             patch.object(backup_views.os, 'name', 'posix'), \
             patch.object(backup_views.shutil, 'which', return_value=None), \
             self.assertRaises(FileNotFoundError):
            backup_views.get_mysql_path()

    def test_logout_is_performed_when_backup_creation_fails(self):
        request = RequestFactory().post('/logout/', {'backup': 'yes'})
        with patch.object(backup_views, 'create_backup_file', side_effect=RuntimeError('dump failed')), \
               patch.object(views, 'logout') as logout_user, \
               self.assertLogs('core.views', level='ERROR'):
            response = views.logout_view(request)

        self.assertEqual(response.status_code, 500)
        self.assertIn(b'"success": false', response.content)
        logout_user.assert_called_once_with(request)


class ProductDetailStockTests(SimpleTestCase):
    def test_fy_invoice_fallback_builds_batch_stock_without_ledger_rows(self):
        transactions = MagicMock()
        transactions.filter.return_value = transactions
        transactions.exists.return_value = False
        purchases = MagicMock()
        purchases.values.return_value = [{
            'product_batch_no': 'RAB-1',
            'product_expiry': '08-2013',
            'product_quantity': 100,
            'product_free_qty': 10,
            'product_MRP': 50,
            'product_purchase_rate': 40,
        }]
        sales = MagicMock()
        sales.values.return_value = [
            {
                'product_batch_no': 'RAB-1',
                'product_expiry': '08-2013',
                'sale_quantity': 20,
                'sale_free_qty': 2,
                'product_MRP': 50,
            },
            {
                'product_batch_no': 'RAB-1',
                'product_expiry': '08-2013',
                'sale_quantity': 30,
                'sale_free_qty': 3,
                'product_MRP': 50,
            },
        ]

        with patch.object(models.InventoryTransaction.objects, 'filter', return_value=transactions), \
             patch.object(utils.PurchaseMaster.objects, 'filter', return_value=purchases) as purchase_filter, \
             patch.object(utils.SalesMaster.objects, 'filter', return_value=sales) as sales_filter:
            stock_info = utils.get_stock_status(101, date(2012, 4, 1), date(2013, 3, 31))

        purchase_filter.assert_called_once_with(
            productid=101,
            product_invoiceid__invoice_date__gte=date(2012, 4, 1),
            product_invoiceid__invoice_date__lte=date(2013, 3, 31),
        )
        sales_filter.assert_called_once_with(
            productid=101,
            sales_invoice_no__sales_invoice_date__gte=date(2012, 4, 1),
            sales_invoice_no__sales_invoice_date__lte=date(2013, 3, 31),
        )
        self.assertEqual(stock_info['purchased'], 100)
        self.assertEqual(stock_info['sold'], 50)
        self.assertEqual(stock_info['current_stock'], 50)
        self.assertEqual(stock_info['current_stock_with_free'], 55)
        self.assertEqual(stock_info['expiry_stock'][0]['batch_no'], 'RAB-1')
        self.assertEqual(stock_info['expiry_stock'][0]['total_qty'], 55)

    def test_fy_totals_use_period_movements_and_stock_uses_fy_end_balance(self):
        transactions = MagicMock()
        transactions.filter.return_value = transactions
        transactions.aggregate.side_effect = [
            {
                'purchased': 100,
                'sold': -35,
                'purchase_returns': -5,
                'sales_returns': 3,
                'stock_issues': -2,
            },
            {'quantity': 71, 'free_quantity': 7},
        ]
        batch_rows = MagicMock()
        batch_rows.order_by.return_value = [
            {
                'batch_no': 'B-OLD',
                'expiry_date': '08-2027',
                'quantity': 71,
                'free_qty': 7,
                'mrp': 50,
                'rate': 40,
            },
        ]
        transactions.values.return_value.annotate.return_value = batch_rows

        with patch.object(
            models.InventoryTransaction.objects,
            'filter',
            return_value=transactions,
        ):
            stock_info = utils.get_stock_status(101, date(2026, 4, 1), date(2027, 3, 31))

        self.assertEqual(stock_info['purchased'], 100)
        self.assertEqual(stock_info['sold'], 35)
        self.assertEqual(stock_info['current_stock'], 71)
        self.assertEqual(stock_info['current_stock_with_free'], 78)
        self.assertEqual(stock_info['expiry_stock'][0]['total_qty'], 78)


class ReorderLevelReportTests(SimpleTestCase):
    def test_purchase_batch_fy_uses_invoice_date_not_line_entry_date(self):
        purchase_queryset = MagicMock()
        purchase_queryset.values_list.return_value.distinct.return_value = [
            (101, 'B-OLD', '08-2013'),
        ]

        with patch.object(
            reorder_level_views.PurchaseMaster.objects,
            'filter',
            return_value=purchase_queryset,
        ) as purchase_filter:
            batches = reorder_level_views._financial_year_purchase_batches(
                [101], date(2012, 4, 1), date(2013, 3, 31)
            )

        purchase_filter.assert_called_once_with(
            productid__in=[101],
            product_invoiceid__invoice_date__gte=date(2012, 4, 1),
            product_invoiceid__invoice_date__lte=date(2013, 3, 31),
        )
        self.assertEqual(batches, {101: {('B-OLD', '08-2013')}})

    def test_fy_sales_include_batches_purchased_in_prior_years(self):
        rows = [
            {
                'productid': 101,
                'product_batch_no': 'B-FY',
                'product_expiry': '08-2025',
                'total_sales': 7,
                'total_free': 2,
            },
            {
                'productid': 101,
                'product_batch_no': 'B-OTHER',
                'product_expiry': '08-2025',
                'total_sales': 30,
                'total_free': 0,
            },
            {
                'productid': 101,
                'product_batch_no': 'B-FY',
                'product_expiry': '08-2026',
                'total_sales': 12,
                'total_free': 0,
            },
        ]
        sales_queryset = MagicMock()
        sales_queryset.values.return_value.annotate.return_value = rows
        challan_queryset = MagicMock()
        challan_queryset.values.return_value.annotate.return_value = [{
            'product_id': 101,
            'product_batch_no': 'B-FY',
            'product_expiry': '08-2025',
            'total_sales': 1,
            'total_free': 1,
        }]
        return_queryset = MagicMock()
        return_queryset.values.return_value.annotate.return_value = [{
            'return_productid': 101,
            'return_product_batch_no': 'B-FY',
            'return_product_expiry': '08-2025',
            'total_returned': 1,
            'total_free_returned': 1,
        }]

        with patch.object(
            reorder_level_views.SalesMaster.objects,
            'filter',
            return_value=sales_queryset,
        ) as sales_filter, patch.object(
            reorder_level_views.CustomerChallanMaster.objects,
            'filter',
            return_value=challan_queryset,
        ) as challan_filter, patch.object(
            reorder_level_views.ReturnSalesMaster.objects,
            'filter',
            return_value=return_queryset,
        ) as returns_filter:
            sales_by_batch = reorder_level_views._financial_year_batch_sales(
                [101], date(2024, 4, 1), date(2025, 3, 31)
            )

        sales_filter.assert_called_once_with(
            productid__in=[101],
            sales_invoice_no__sales_invoice_date__gte=date(2024, 4, 1),
            sales_invoice_no__sales_invoice_date__lte=date(2025, 3, 31),
        )
        challan_filter.assert_called_once_with(
            product_id__in=[101],
            customer_challan_id__customer_challan_date__gte=date(2024, 4, 1),
            customer_challan_id__customer_challan_date__lte=date(2025, 3, 31),
        )
        returns_filter.assert_called_once_with(
            return_productid__in=[101],
            return_sales_invoice_no__return_sales_invoice_date__gte=date(2024, 4, 1),
            return_sales_invoice_no__return_sales_invoice_date__lte=date(2025, 3, 31),
        )
        self.assertEqual(sales_by_batch, {
            (101, 'B-FY', '08-2025'): 9.0,
            (101, 'B-OTHER', '08-2025'): 30.0,
            (101, 'B-FY', '08-2026'): 12.0,
        })
        self.assertEqual(
            reorder_level_views._financial_year_product_sales(sales_by_batch)[101],
            51.0,
        )

    def test_reorder_report_keeps_only_batches_purchased_and_sold_in_selected_fy(self):
        purchase_batches = {
            101: {('B-SOLD', '08-2026'), ('B-UNSOLD', '08-2026')},
            202: {('B-NOT-PURCHASED', '08-2026')},
        }
        sales_by_batch = {
            (101, 'B-SOLD', '08-2026'): 5.0,
            (101, 'B-UNSOLD', '08-2026'): 0.0,
            (202, 'B-NOT-PURCHASED', '08-2026'): 3.0,
        }

        qualifying_batches, qualifying_sales = (
            reorder_level_views._financial_year_purchased_and_sold_batches(
                purchase_batches, sales_by_batch
            )
        )

        self.assertEqual(qualifying_batches, {101: {('B-SOLD', '08-2026')}})
        self.assertEqual(qualifying_sales, {(101, 'B-SOLD', '08-2026'): 5.0})

    def test_reorder_stats_use_fy_average_lead_time_and_free_stock(self):
        batch = MagicMock()
        batch.current_stock = 4
        batch.current_free_qty = 2

        stats = reorder_level_views._product_reorder_stats(
            None, [batch], 120, date(2024, 4, 1), date(2025, 3, 31)
        )

        self.assertEqual(stats.avg_monthly_sale, 10.0)
        self.assertEqual(stats.reorder_level, 9.86)
        self.assertEqual(stats.total_available, 6.0)
        self.assertEqual(stats.reorder_needed, 3.86)

    def test_batch_inventory_uses_exact_inventory_transaction_key(self):
        purchase = MagicMock()
        purchase.productid_id = 101
        purchase.product_batch_no = 'B-LEDGER'
        purchase.product_expiry = '08-2025'
        purchase.product_MRP = 55
        purchase.product_purchase_rate = 40
        purchase.rate_a = 45
        purchase.rate_b = 46
        purchase.rate_c = 47

        purchases = MagicMock()
        purchases.order_by.return_value = [purchase]
        rates = MagicMock()
        rates.values.return_value = [{
            'productid': 101,
            'product_batch_no': 'B-LEDGER',
            'rate_A': 50,
            'rate_B': 51,
            'rate_C': 52,
        }]
        transactions = MagicMock()
        transactions.values.return_value.annotate.return_value = [
            {
                'product_id': 101,
                'batch_no': 'B-LEDGER',
                'expiry_date': '08-2025',
                'total_stock': 6,
                'total_free_stock': 2,
            },
            {
                'product_id': 101,
                'batch_no': 'B-OTHER',
                'expiry_date': '08-2025',
                'total_stock': 99,
                'total_free_stock': 9,
            },
        ]

        with patch.object(
            reorder_level_views.PurchaseMaster.objects,
            'filter',
            return_value=purchases,
        ), patch.object(
            reorder_level_views.SaleRateMaster.objects,
            'filter',
            return_value=rates,
        ), patch.object(
            reorder_level_views.InventoryTransaction.objects,
            'filter',
            return_value=transactions,
        ) as transaction_filter:
            batches_by_product = reorder_level_views._financial_year_batch_inventory(
                [101], {101: {('B-LEDGER', '08-2025')}},
                date(2024, 4, 1), date(2025, 3, 31),
            )

        transaction_filter.assert_called_once_with(product_id__in=[101])
        batch = batches_by_product[101][0]
        self.assertEqual(batch.batch_no, 'B-LEDGER')
        self.assertEqual(batch.current_stock, 6.0)
        self.assertEqual(batch.current_free_qty, 2.0)
        self.assertEqual(batch.mrp, 55)
        self.assertEqual(batch.purchase_rate, 40)
        self.assertEqual((batch.rate_a, batch.rate_b, batch.rate_c), (50, 51, 52))

    def test_reorder_report_uses_selected_financial_year_window(self):
        request = RequestFactory().get('/reports/reorder-level/', {'financial_year': '2022'})
        request.session = {'selected_year': 2024}

        fake_batch = MagicMock()
        fake_batch.batch_no = 'B-100'
        fake_batch.expiry_date = '08-2024'
        fake_batch.mrp = 50.0
        fake_batch.purchase_rate = 40.0
        fake_batch.current_stock = 10.0
        fake_batch.current_free_qty = 0.0
        fake_batch.rate_a = 1.0
        fake_batch.rate_b = 2.0
        fake_batch.rate_c = 3.0

        fake_product = MagicMock()
        fake_product.productid = 101
        fake_product.product_name = 'Test Product'
        fake_product.product_company = 'Test Company'
        fake_product.product_packing = '10s'

        fake_batch_queryset = MagicMock()
        fake_batch_queryset.exists.return_value = True
        fake_batch_queryset.__iter__ = lambda self: iter([fake_batch])
        fake_batch_queryset.order_by.return_value = fake_batch_queryset
        fake_batch_queryset.filter.return_value = fake_batch_queryset

        fake_product.batch_caches.filter.return_value = fake_batch_queryset

        fake_queryset = MagicMock()
        fake_queryset.all.return_value = [fake_product]
        fake_queryset.filter.return_value = fake_queryset

        fake_purchase_queryset = MagicMock()
        fake_purchase_queryset.values_list.return_value.distinct.return_value = [('B-100', '08-2024')]

        with patch.object(reorder_level_views.ProductMaster.objects, 'prefetch_related', return_value=fake_queryset), \
             patch.object(reorder_level_views.PurchaseMaster.objects, 'filter', return_value=fake_purchase_queryset), \
             patch.object(reorder_level_views.Pharmacy_Details.objects, 'first', return_value=None), \
             patch.object(reorder_level_views, '_product_reorder_stats', return_value=(0, 0, 0, 0)) as mock_stats:
            reorder_level_views.reorder_level_report.__wrapped__(request)

        self.assertEqual(mock_stats.call_args[0][2], date(2022, 4, 1))
        self.assertEqual(mock_stats.call_args[0][3], date(2023, 3, 31))
        self.assertEqual(request.session['selected_year'], 2022)


class CombinedSalesInvoiceDateTests(SimpleTestCase):
    def test_credit_sales_invoice_does_not_record_payment_or_use_submitted_amount(self):
        request = RequestFactory().post(
            '/sales/add-with-products/',
            {
                'sales_invoice_date': '2026-06-01',
                'products_data': '[]',
                'initial_payment_mode': 'credit',
                'initial_payment_amount': '40.50',
            },
        )
        request.session = {'selected_year': 2026}
        request.user = MagicMock(is_authenticated=True)

        customer = MagicMock(customer_type='TYPE-A')
        invoice = MagicMock(
            sales_invoice_no='INV-TEST',
            sales_invoice_date=date(2026, 6, 1),
            sales_invoice_total=100,
            sales_invoice_paid=0,
            balance_due=100,
            customerid=customer,
        )

        class FormStub:
            cleaned_data = {
                'sales_invoice_date': date(2026, 6, 1),
                'customerid': customer,
            }
            errors = {}

            def is_valid(self):
                return True

            def save(self, commit=False):
                return invoice

        with patch.object(views, 'SalesInvoiceForm', return_value=FormStub()), \
             patch.object(views, 'generate_sales_invoice_number', return_value='INV-TEST'), \
             patch.object(views.SalesInvoicePaid.objects, 'create') as create_payment, \
             patch.object(views.transaction, 'atomic', return_value=nullcontext()), \
             patch.object(views, '_auto_adjust_customer_advance', return_value='') as adjust_advance, \
             patch.object(views, 'redirect', return_value=object()), \
             patch.object(views.messages, 'info'), \
             patch.object(views.messages, 'success'):
            views.add_sales_invoice_with_products.__wrapped__(request)

        create_payment.assert_not_called()
        adjust_advance.assert_not_called()

    def test_cash_sales_invoice_records_full_invoice_total(self):
        request = RequestFactory().post(
            '/sales/add-with-products/',
            {
                'sales_invoice_date': '2026-06-01',
                'products_data': '[]',
                'initial_payment_mode': 'cash',
                'initial_payment_amount': '40.50',
            },
        )
        request.session = {'selected_year': 2026}
        request.user = MagicMock(is_authenticated=True)

        customer = MagicMock(customer_type='TYPE-A')
        invoice = MagicMock(
            sales_invoice_no='INV-TEST',
            sales_invoice_date=date(2026, 6, 1),
            sales_invoice_total=100,
            sales_invoice_paid=0,
            balance_due=100,
            customerid=customer,
        )

        class FormStub:
            cleaned_data = {
                'sales_invoice_date': date(2026, 6, 1),
                'customerid': customer,
            }
            errors = {}

            def is_valid(self):
                return True

            def save(self, commit=False):
                return invoice

        with patch.object(views, 'SalesInvoiceForm', return_value=FormStub()), \
             patch.object(views, 'generate_sales_invoice_number', return_value='INV-TEST'), \
             patch.object(views.SalesInvoicePaid.objects, 'create') as create_payment, \
             patch.object(views.transaction, 'atomic', return_value=nullcontext()), \
             patch.object(views, '_auto_adjust_customer_advance', return_value=''), \
             patch.object(views, 'redirect', return_value=object()), \
             patch.object(views.messages, 'info'), \
             patch.object(views.messages, 'success'):
            views.add_sales_invoice_with_products.__wrapped__(request)

        create_payment.assert_called_once_with(
            sales_ip_invoice_no=invoice,
            sales_payment_date=date(2026, 6, 1),
            sales_payment_amount=100.0,
            sales_payment_mode='Cash',
            sales_payment_ref_no='',
        )

    def test_invoice_outside_selected_fy_is_not_saved(self):
        request = RequestFactory().post(
            '/sales/add-with-products/',
            {'sales_invoice_date': '2024-03-31'},
        )
        request.session = {'selected_year': 2024}
        request.user = MagicMock(is_authenticated=True)

        class FormStub:
            cleaned_data = {'sales_invoice_date': date(2024, 3, 31)}
            errors = {}
            save = MagicMock()

            def is_valid(self):
                return not self.errors

            def add_error(self, field, error):
                self.errors[field] = [error]

        form = FormStub()
        with patch.object(views, 'SalesInvoiceForm', return_value=form), \
             patch.object(views.CustomerMaster.objects, 'select_related') as customers, \
             patch.object(views.ProductMaster.objects, 'only') as products, \
             patch.object(views.InvoiceSeries.objects, 'filter') as series, \
             patch.object(views.messages, 'error'), \
             patch.object(views, 'render', return_value=object()) as render:
            customers.return_value.order_by.return_value = []
            products.return_value.order_by.return_value = []
            series.return_value.order_by.return_value = []

            views.add_sales_invoice_with_products.__wrapped__(request)

        form.save.assert_not_called()
        self.assertIn('sales_invoice_date', form.errors)
        self.assertEqual(render.call_args.args[2]['fy_start'], '2024-04-01')
        self.assertEqual(render.call_args.args[2]['fy_end'], '2025-03-31')


class PurchaseReturnDateTests(SimpleTestCase):
    def test_return_outside_selected_fy_is_not_saved(self):
        request = RequestFactory().post(
            '/returns/add/',
            {'returninvoice_date': '31-03-2024'},
        )
        request.session = {'selected_year': 2024}
        request.user = MagicMock(is_authenticated=True)

        class FormStub:
            cleaned_data = {'returninvoice_date': date(2024, 3, 31)}
            errors = {}
            save = MagicMock()

            def is_valid(self):
                return not self.errors

            def add_error(self, field, error):
                self.errors[field] = [error]

        form = FormStub()
        with patch.object(views, 'PurchaseReturnInvoiceForm', return_value=form), \
             patch.object(views.transaction, 'atomic') as atomic, \
             patch.object(views.ReturnInvoiceMaster.objects, 'filter') as returns, \
             patch.object(views.SupplierMaster.objects, 'all') as suppliers, \
             patch.object(views.ProductMaster.objects, 'all') as products, \
             patch.object(views.messages, 'error'), \
             patch.object(views, 'render', return_value=object()) as render:
            atomic.return_value.__enter__.return_value = None
            atomic.return_value.__exit__.return_value = False
            returns.return_value.exists.return_value = False
            suppliers.return_value.order_by.return_value = []
            products.return_value.order_by.return_value = []

            views.add_purchase_return.__wrapped__(request)

        form.save.assert_not_called()
        self.assertIn('returninvoice_date', form.errors)
        self.assertEqual(render.call_args.args[2]['fy_start'], '2024-04-01')
        self.assertEqual(render.call_args.args[2]['fy_end'], '2025-03-31')


class PurchaseReturnBatchRateTests(SimpleTestCase):
    def test_batch_selector_returns_purchase_rate_for_purchase_and_challan_batches(self):
        request = RequestFactory().get(
            '/api/product-batch-selector/',
            {'product_id': '1'},
        )
        request.user = MagicMock(is_authenticated=True)
        product = MagicMock(product_packing='10 tablets')
        purchase_rows = [{
            'product_batch_no': 'PUR-1',
            'product_expiry': '12-2027',
            'product_MRP': 25,
            'product_actual_rate': 12.5,
            'product_free_qty': 0,
            'product_packing': '10 tablets',
        }]
        challan_rows = [{
            'product_batch_no': 'CH-1',
            'product_expiry': '01-2028',
            'product_mrp': 30,
            'product_purchase_rate': 15,
            'product_packing': '10 tablets',
        }]
        purchase_queryset = MagicMock()
        purchase_queryset.values.return_value.distinct.return_value = purchase_rows
        challan_queryset = MagicMock()
        challan_queryset.values.return_value.distinct.return_value = challan_rows

        with patch.object(views.ProductMaster.objects, 'get', return_value=product), \
             patch.object(views.PurchaseMaster.objects, 'filter', return_value=purchase_queryset), \
             patch.object(views.SupplierChallanMaster.objects, 'filter', return_value=challan_queryset), \
             patch.object(views.SaleRateMaster.objects, 'get', side_effect=views.SaleRateMaster.DoesNotExist), \
             patch.object(views, 'get_batch_stock_status', return_value=(5, 0, True)):
            response = views.get_product_batch_selector.__wrapped__(request)

        batches = json.loads(response.content)['batches']
        self.assertEqual(
            {batch['batch_no']: batch['purchase_rate'] for batch in batches},
            {'PUR-1': 12.5, 'CH-1': 15.0},
        )


class ReturnSettlementEditApiTests(TestCase):
    def setUp(self):
        self.supplier = models.SupplierMaster.objects.create(
            supplier_name='Return Settlement Supplier',
            supplier_mobile='9000000001',
        )
        self.customer = models.CustomerMaster.objects.create(
            customer_name='Return Settlement Customer',
        )
        self.purchase_return = models.ReturnInvoiceMaster.objects.create(
            returninvoiceid='PR-SETTLE-EDIT',
            returninvoice_date=date(2026, 6, 10),
            returnsupplierid=self.supplier,
            returninvoice_total=100,
            returninvoice_paid=0,
            credit_note_issued=False,
        )
        self.sales_return = models.ReturnSalesInvoiceMaster.objects.create(
            return_sales_invoice_no='SR-SETTLE-EDIT',
            return_sales_invoice_date=date(2026, 6, 10),
            return_sales_customerid=self.customer,
            return_sales_invoice_total=100,
            return_sales_invoice_paid=0,
            credit_note_issued=False,
        )

    def _post_json(self, view, payload):
        request = RequestFactory().post(
            '/',
            json.dumps(payload),
            content_type='application/json',
        )
        request.user = SimpleNamespace(is_authenticated=True, user_type='admin')
        return view.__wrapped__(request)

    def test_purchase_return_settlement_updates_refund_and_credit_note(self):
        response = self._post_json(
            views.update_purchase_return_settlement_api,
            {
                'return_id': self.purchase_return.returninvoiceid,
                'refund_selected': True,
                'refund_amount': '40.00',
                'credit_note_issued': True,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.purchase_return.refresh_from_db()
        self.assertEqual(self.purchase_return.returninvoice_paid, 40)
        self.assertTrue(self.purchase_return.credit_note_issued)
        self.assertEqual(self.purchase_return.balance_due, 60)
        payment = models.PurchaseReturnInvoicePaid.objects.get(
            pr_ip_returninvoiceid=self.purchase_return
        )
        self.assertEqual(payment.pr_payment_amount, 40)

        response = self._post_json(
            views.update_purchase_return_settlement_api,
            {
                'return_id': self.purchase_return.returninvoiceid,
                'refund_selected': False,
                'refund_amount': '0',
                'credit_note_issued': False,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.purchase_return.refresh_from_db()
        self.assertEqual(self.purchase_return.returninvoice_paid, 0)
        self.assertFalse(self.purchase_return.credit_note_issued)
        self.assertFalse(
            models.PurchaseReturnInvoicePaid.objects.filter(
                pr_ip_returninvoiceid=self.purchase_return
            ).exists()
        )

    def test_sales_return_settlement_updates_refund_and_credit_note(self):
        response = self._post_json(
            views.update_sales_return_settlement_api,
            {
                'return_id': self.sales_return.return_sales_invoice_no,
                'refund_selected': True,
                'refund_amount': '25.00',
                'credit_note_issued': True,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.sales_return.refresh_from_db()
        self.assertEqual(self.sales_return.return_sales_invoice_paid, 25)
        self.assertTrue(self.sales_return.credit_note_issued)
        self.assertEqual(self.sales_return.available_credit, 75)
        payment = models.ReturnSalesInvoicePaid.objects.get(
            return_sales_ip_invoice_no=self.sales_return
        )
        self.assertEqual(payment.return_sales_payment_amount, 25)

    def test_applied_return_credit_cannot_be_cancelled(self):
        self.purchase_return.credit_note_issued = True
        self.purchase_return.save(update_fields=['credit_note_issued'])
        purchase_invoice = models.InvoiceMaster.objects.create(
            invoice_no='PI-SETTLE-EDIT',
            invoice_date=date(2026, 6, 1),
            invoice_financial_year='2026-27',
            supplierid=self.supplier,
            transport_charges=0,
            invoice_total=100,
        )
        models.ReturnCreditAdjustment.objects.create(
            purchase_invoice=purchase_invoice,
            return_invoice=self.purchase_return,
            amount=20,
            adjustment_date=date(2026, 6, 10),
        )

        response = self._post_json(
            views.update_purchase_return_settlement_api,
            {
                'return_id': self.purchase_return.returninvoiceid,
                'refund_selected': False,
                'refund_amount': '0',
                'credit_note_issued': False,
            },
        )

        self.assertEqual(response.status_code, 400)
        self.purchase_return.refresh_from_db()
        self.assertTrue(self.purchase_return.credit_note_issued)
