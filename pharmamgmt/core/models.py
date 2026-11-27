from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils import timezone
from django.core.validators import MinValueValidator
from datetime import datetime
from decimal import Decimal
import csv
from django.http import HttpResponse
from django.db.models import Q, F
from PIL import Image
import os
from .year_filter_utils import get_financial_year_label

# Create your models here.
class Web_User(AbstractUser):
    username=models.CharField(max_length=150, unique=True, null=False, blank=False)
    password=models.CharField(max_length=100)
    user_type=models.CharField(max_length=50)
    user_contact=models.CharField(max_length=100)
    path = models.ImageField(upload_to='images/', blank=True, null=True)
    profile_picture = models.ImageField(upload_to='images/', blank=True, null=True)    
    user_isactive=models.DecimalField(max_digits=1,decimal_places=0, default=0)
    
    def __str__(self):  
        return self.username
  
    
class Pharmacy_Details(models.Model):
    pharmaname=models.CharField(max_length=300)
    pharmaweburl=models.CharField(max_length=150)
    proprietorname=models.CharField(max_length=100)
    proprietorcontact=models.CharField(max_length=12)
    proprietoremail=models.CharField(max_length=100)
    
    def __str__(self):
        return self.pharmaname

class ProductMaster(models.Model):
    productid=models.BigAutoField(primary_key=True, auto_created=True)
    product_name=models.CharField(max_length=200, db_index=True)
    product_company=models.CharField(max_length=200, db_index=True)
    product_packing=models.CharField(max_length=20)
    product_image=models.ImageField(upload_to='images/',default='images/medicine_default.png', null=True)

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.product_image and self.product_image.name != 'images/medicine_default.png':
            try:
                img_path = self.product_image.path
                img = Image.open(img_path)
                img = img.convert('RGB')
                if img.width > 800 or img.height > 800:
                    img.thumbnail((800, 800), Image.LANCZOS)
                img.save(img_path, 'JPEG', quality=75, optimize=True)
            except Exception:
                pass
    product_salt=models.CharField(max_length=300, default=None, db_index=True)
    product_category=models.CharField(max_length=30, default=None, db_index=True)
    product_hsn=models.CharField(max_length=20, default=None)
    product_hsn_percent=models.CharField(max_length=20, default=None)
    product_barcode=models.CharField(max_length=50, blank=True, null=True, unique=True, help_text="Product barcode for scanning")
    
    class Meta:
        indexes = [
            models.Index(fields=['product_name', 'product_company'], name='idx_prod_name_company'),
        ]
    
    def __str__(self):
        return f"{self.product_name} ({self.product_company})"
    
class SupplierMaster(models.Model):
    supplierid=models.BigAutoField(primary_key=True, auto_created=True)
    supplier_name=models.CharField(max_length=200)
    supplier_type=models.CharField(max_length=200, blank=True, default='')
    supplier_address=models.CharField(max_length=200, blank=True, default='')
    supplier_mobile=models.CharField(max_length=15)
    supplier_whatsapp=models.CharField(max_length=15, blank=True, default='')
    supplier_emailid=models.CharField(max_length=60, blank=True, default='')
    supplier_spoc=models.CharField(max_length=100, blank=True, default='')
    supplier_dlno=models.CharField(max_length=30, blank=True, default='')
    supplier_gstno=models.CharField(max_length=20, blank=True, default='')
    supplier_bank=models.CharField(max_length=200, blank=True, default='')
    supplier_branch=models.CharField(max_length=200, blank=True, default='NA')
    supplier_bankaccountno=models.CharField(max_length=30, blank=True, default='')
    supplier_bankifsc=models.CharField(max_length=20, blank=True, default='')
    supplier_upi=models.CharField(max_length=50, null=True, blank=True, default='')
    
    def __str__(self):
        return self.supplier_name

class CustomerMaster(models.Model):
    customerid=models.BigAutoField(primary_key=True, auto_created=True)
    customer_name=models.CharField(max_length=200, default='NA')
    customer_type=models.CharField(max_length=200, blank=True, default='TYPE-A')
    customer_address=models.CharField(max_length=200, blank=True, default='NA')
    customer_mobile=models.CharField(max_length=15, blank=True, default='NA')
    customer_whatsapp=models.CharField(max_length=15, blank=True, default='NA')
    customer_emailid=models.CharField(max_length=60, blank=True, default='NA')
    customer_spoc=models.CharField(max_length=100, blank=True, default='NA')
    customer_dlno=models.CharField(max_length=30, blank=True, default='NA')
    customer_gstno=models.CharField(max_length=20, blank=True, default='NA')
    customer_food_license_no=models.CharField(max_length=30, blank=True, default='NA')
    customer_credit_days=models.IntegerField(blank=True, default=0)
    
    def __str__(self):
        return self.customer_name

class InvoiceMaster(models.Model):
    invoiceid=models.BigAutoField(primary_key=True, auto_created=True)
    invoice_no=models.CharField(max_length=20)
    invoice_date=models.DateField(null=False, blank=False, default=timezone.now)
    invoice_financial_year=models.CharField(max_length=7)
    supplierid=models.ForeignKey(SupplierMaster, on_delete=models.CASCADE)
    transport_charges=models.FloatField()
    invoice_total=models.FloatField(null=False, blank=False)
    invoice_paid=models.FloatField(null=False, blank=False, default=0)
    whole_discount_amount=models.FloatField(default=0.0)
    total_tax=models.FloatField(null=True, blank=True, default=None)
    payment_status=models.CharField(max_length=20, choices=[
        ('pending', 'Pending'),
        ('partial', 'Partially Paid'),
        ('paid', 'Fully Paid'),
        ('overdue', 'Overdue')
    ], default='pending')
    

    def save(self, *args, **kwargs):
        self.invoice_financial_year = get_financial_year_label(self.invoice_date)
        update_fields = kwargs.get('update_fields')
        if update_fields:
            kwargs['update_fields'] = set(update_fields) | {'invoice_financial_year'}
        super().save(*args, **kwargs)
    
    def __str__(self):
        return f"Invoice #{self.invoice_no} - {self.supplierid.supplier_name}"
    
    @property
    def balance_due(self):
        return max(
            0,
            self.invoice_total - self.invoice_paid - self.return_credit_adjusted,
        )

    @property
    def return_credit_adjusted(self):
        prefetched = getattr(self, '_prefetched_objects_cache', {}).get(
            'applied_return_credits'
        )
        if prefetched is not None:
            return sum(adjustment.amount for adjustment in prefetched)
        return self.applied_return_credits.aggregate(
            total=models.Sum('amount')
        )['total'] or 0

class InvoicePaid(models.Model):
    payment_id=models.BigAutoField(primary_key=True, auto_created=True)
    ip_invoiceid=models.ForeignKey(InvoiceMaster, on_delete=models.CASCADE)
    supplier_advance=models.ForeignKey(
        'SupplierAdvance', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='applications',
    )
    payment_date=models.DateField(null=False, blank=False, default=timezone.now)
    payment_amount=models.FloatField()
    payment_mode=models.CharField(max_length=30, null=True)
    payment_ref_no=models.CharField(max_length=30, null=True)
    
    def __str__(self):
        return f"Payment of {self.payment_amount} for Invoice #{self.ip_invoiceid.invoice_no}"

class PurchaseMaster(models.Model):
    purchaseid=models.BigAutoField(primary_key=True, auto_created=True) 
    product_supplierid=models.ForeignKey(SupplierMaster, on_delete=models.CASCADE)
    product_invoiceid=models.ForeignKey(InvoiceMaster, on_delete=models.CASCADE, default=1)
    product_invoice_no=models.CharField(max_length=20)
    productid=models.ForeignKey(ProductMaster, on_delete=models.CASCADE)
    product_name=models.CharField(max_length=200)
    product_company=models.CharField(max_length=200)
    product_packing=models.CharField(max_length=20)
    product_batch_no=models.CharField(max_length=20)
    product_expiry=models.CharField(max_length=7, help_text="Format: MM-YYYY") 
    product_MRP=models.FloatField()
    product_purchase_rate=models.FloatField()  
    product_quantity=models.FloatField()
    product_free_qty=models.FloatField(default=0.0, help_text="Free quantity received")
    product_scheme=models.FloatField(default=0.0)
    product_discount_got=models.FloatField()
    product_transportation_charges=models.FloatField()   
    actual_rate_per_qty=models.FloatField(default=0.0)  
    product_actual_rate=models.FloatField(default=0.0)
    total_amount=models.FloatField(default=0.0)  
    purchase_entry_date=models.DateTimeField(default=timezone.now)
    CGST=models.FloatField(default=0.0)
    SGST=models.FloatField(default=0.0)
    purchase_calculation_mode=models.CharField(max_length=10, default='flat')
    rate_a=models.FloatField(default=0.0, blank=True)
    rate_b=models.FloatField(default=0.0, blank=True)
    rate_c=models.FloatField(default=0.0, blank=True)
    source_challan_no=models.CharField(max_length=50, blank=True, null=True)
    source_challan_date=models.DateField(blank=True, null=True)
    #calculation_mode indicates how discount is calculated by flat-rupees or %-percent
    
    def __str__(self):
        return f"{self.product_name} - {self.product_batch_no} - {self.product_quantity}"

class SalesInvoiceMaster(models.Model):
    sales_invoice_no=models.CharField(primary_key=True, max_length=20)
    sales_invoice_date=models.DateField(null=False, blank=False)
    customerid=models.ForeignKey(CustomerMaster, on_delete=models.CASCADE)
    invoice_series=models.ForeignKey('InvoiceSeries', on_delete=models.SET_NULL, null=True, blank=True)
    sales_transport_charges=models.FloatField(default=0)
    sales_invoice_paid=models.FloatField(null=False, blank=False, default=0)
    whole_discount_amount=models.FloatField(default=0)
    total_tax=models.FloatField(null=True, blank=True, default=None)
    
    def __str__(self):
        return f"Sales Invoice #{self.sales_invoice_no} - {self.customerid.customer_name}"
    
    @property
    def sales_invoice_total(self):
        """Calculate the invoice total using its selected tax, charges, and discount."""
        from django.db.models import Sum
        sales = SalesMaster.objects.filter(sales_invoice_no=self.sales_invoice_no)
        products_sum = sales.aggregate(Sum('sale_total_amount'))['sale_total_amount__sum'] or 0
        if self.total_tax is not None:
            calculated_tax = 0
            for sale in sales.only(
                'sale_rate',
                'sale_quantity',
                'sale_discount',
                'sale_calculation_mode',
                'sale_cgst',
                'sale_sgst',
            ):
                base = sale.sale_rate * sale.sale_quantity
                discount = (
                    base * sale.sale_discount / 100
                    if sale.sale_calculation_mode == 'percentage'
                    else sale.sale_discount
                )
                taxable_amount = base - discount
                calculated_tax += taxable_amount * (sale.sale_cgst + sale.sale_sgst) / 100
            products_sum += self.total_tax - calculated_tax
        raw = products_sum + (self.sales_transport_charges or 0) - (self.whole_discount_amount or 0)
        return round(raw)

    @sales_invoice_total.setter
    def sales_invoice_total(self, value):
        """Ignored - total is computed dynamically from sales items."""
        pass

    @sales_invoice_total.setter
    def sales_invoice_total(self, value):
        """Setter is ignored - total is always computed dynamically from sales items."""
        pass
    
    @property
    def return_credit_adjusted(self):
        prefetched = getattr(self, '_prefetched_objects_cache', {}).get(
            'applied_return_credits'
        )
        return (
            sum(adjustment.amount for adjustment in prefetched)
            if prefetched is not None
            else self.applied_return_credits.aggregate(
                total=models.Sum('amount')
            )['total'] or 0
        )

    @property
    def balance_due(self):
        return_credit = self.return_credit_adjusted
        return max(0, self.sales_invoice_total - self.sales_invoice_paid - return_credit)

    @property
    def settled_amount(self):
        return min(
            self.sales_invoice_total,
            self.sales_invoice_paid + self.return_credit_adjusted,
        )

class SalesMaster(models.Model):
    id = models.BigAutoField(primary_key=True, auto_created=True)
    sales_invoice_no=models.ForeignKey(SalesInvoiceMaster, on_delete=models.CASCADE)
    customerid=models.ForeignKey(CustomerMaster, on_delete=models.CASCADE)
    productid=models.ForeignKey(ProductMaster, on_delete=models.CASCADE)
    product_name=models.CharField(max_length=200, default='NA')
    product_company=models.CharField(max_length=200, blank=True, default='NA')
    product_packing=models.CharField(max_length=20, blank=True, default='NA')
    product_batch_no=models.CharField(max_length=20)
    product_expiry=models.CharField(max_length=7, help_text="Format: MM-YYYY")
    product_MRP=models.FloatField(default=0.0)
    sale_rate=models.FloatField(default=0.0)
    sale_quantity=models.FloatField(default=0.0)
    sale_free_qty=models.FloatField(default=0.0, help_text='Free quantity given')
    sale_scheme=models.FloatField(default=0.0)
    sale_discount=models.FloatField(default=0.0)
    sale_cgst=models.FloatField(default=0.0)
    sale_sgst=models.FloatField(default=0.0)
    sale_total_amount=models.FloatField(default=0.0)
    sale_entry_date=models.DateTimeField(default=timezone.now)
    rate_applied=models.CharField(max_length=10, blank=True, default='NA')
    sale_calculation_mode=models.CharField(max_length=10, default='flat') 
    #calculation_mode indicates how discount is calculated by flat-rupees or %-percent
    source_challan_no=models.CharField(max_length=50, blank=True, null=True, help_text='Source customer challan number if pulled from challan')
    source_challan_date=models.DateField(blank=True, null=True, help_text='Source customer challan date if pulled from challan')
   
    def __str__(self):
        return f"{self.product_name} - {self.product_batch_no} - {self.sale_quantity}"

class SalesInvoicePaid(models.Model):
    sales_payment_id=models.BigAutoField(primary_key=True, auto_created=True)
    sales_ip_invoice_no=models.ForeignKey(SalesInvoiceMaster, on_delete=models.CASCADE)
    customer_advance=models.ForeignKey(
        'CustomerAdvance',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='applications',
    )
    sales_payment_date=models.DateField(default=timezone.now)
    sales_payment_amount=models.FloatField()
    sales_payment_mode=models.CharField(max_length=30, default='NA')
    sales_payment_ref_no=models.CharField(max_length=30,default='NA')
    
    def __str__(self):
        return f"Payment of {self.sales_payment_amount} for Sales Invoice #{self.sales_ip_invoice_no.sales_invoice_no}"


class SalesReturnCreditAdjustment(models.Model):
    sales_invoice = models.ForeignKey(
        SalesInvoiceMaster,
        on_delete=models.CASCADE,
        related_name='applied_return_credits',
    )
    return_invoice = models.ForeignKey(
        'ReturnSalesInvoiceMaster',
        on_delete=models.CASCADE,
        related_name='credit_adjustments',
    )
    amount = models.FloatField()
    adjustment_date = models.DateField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['sales_invoice', 'return_invoice'],
                name='unique_sales_return_credit_per_invoice',
            ),
            models.CheckConstraint(
                check=models.Q(amount__gt=0),
                name='sales_return_credit_adjustment_positive',
            ),
        ]


class ProductRateMaster(models.Model):
    rate_productid=models.ForeignKey(ProductMaster, on_delete=models.CASCADE)
    rate_A=models.FloatField(default=0.0)
    rate_B=models.FloatField(default=0.0)
    rate_C=models.FloatField(default=0.0)
    rate_date=models.DateField(null=False, blank=False, default=timezone.now)
    
    def __str__(self):
        return f"Rates for {self.rate_productid.product_name} as of {self.rate_date}"

class ReturnInvoiceMaster(models.Model):
    WHOLE_DISCOUNT_CHOICES = [
        ('flat', 'Flat'),
        ('percentage', 'Percentage'),
    ]

    returninvoiceid=models.CharField(primary_key=True, max_length=20)
    returninvoice_date=models.DateField(null=False, blank=False, default=timezone.now)
    returnsupplierid=models.ForeignKey(SupplierMaster, on_delete=models.CASCADE)
    return_charges=models.FloatField(default=0)
    whole_discount_amount=models.FloatField(default=0.0)
    whole_discount_type=models.CharField(max_length=20, choices=WHOLE_DISCOUNT_CHOICES, default='percentage')
    total_tax=models.FloatField(null=True, blank=True, default=0.0)
    returninvoice_total=models.FloatField(null=False, blank=False)
    returninvoice_paid=models.FloatField(null=False, blank=False, default=0)
    credit_note_issued=models.BooleanField(default=True)
   
    def __str__(self):
        return f"Return Invoice #{self.returninvoiceid} - {self.returnsupplierid.supplier_name}"
    
    @property
    def balance_due(self):
        prefetched = getattr(self, '_prefetched_objects_cache', {}).get(
            'credit_adjustments'
        )
        adjusted = (
            sum(adjustment.amount for adjustment in prefetched)
            if prefetched is not None
            else self.credit_adjustments.aggregate(
                total=models.Sum('amount')
            )['total'] or 0
        )
        return max(0, self.returninvoice_total - self.refund_received - adjusted)

    @property
    def refund_received(self):
        prefetched_payments = getattr(self, '_prefetched_objects_cache', {}).get(
            'return_payments'
        )
        recorded_refunds = (
            sum(payment.pr_payment_amount for payment in prefetched_payments)
            if prefetched_payments is not None
            else self.return_payments.aggregate(
                total=models.Sum('pr_payment_amount')
            )['total'] or 0
        )
        return max(self.returninvoice_paid, recorded_refunds)

    @property
    def credit_note_amount(self):
        if not self.credit_note_issued:
            return 0
        return max(0, self.returninvoice_total - self.refund_received)

    @property
    def payment_status(self):
        if self.refund_received >= self.returninvoice_total:
            return 'Received'
        prefetched_adjustments = getattr(self, '_prefetched_objects_cache', {}).get(
            'credit_adjustments'
        )
        adjusted = (
            sum(adjustment.amount for adjustment in prefetched_adjustments)
            if prefetched_adjustments is not None
            else self.credit_adjustments.aggregate(
                total=models.Sum('amount')
            )['total'] or 0
        )
        if self.refund_received > 0:
            if not self.credit_note_issued:
                return 'Partially Received'
            if adjusted > 0:
                return 'Partially Received / Partially Adjusted'
            return 'Partially Received / Credit Available'
        if not self.credit_note_issued:
            return 'Pending'
        if self.balance_due <= 0.01:
            return 'Adjusted'
        if adjusted > 0:
            return 'Partially Adjusted'
        return 'Credit Note Issued'

class PurchaseReturnInvoicePaid(models.Model):
    pr_payment_id=models.BigAutoField(primary_key=True, auto_created=True)
    pr_ip_returninvoiceid=models.ForeignKey(
        ReturnInvoiceMaster,
        on_delete=models.CASCADE,
        related_name='return_payments',
    )
    pr_payment_date=models.DateField(null=False, blank=False, default=timezone.now)
    pr_payment_amount=models.FloatField()
    pr_payment_mode=models.CharField(max_length=30, null=True)
    pr_payment_ref_no=models.CharField(max_length=30, null=True)
    
    def __str__(self):
        return f"Return Payment of {self.pr_payment_amount} for Return Invoice #{self.pr_ip_returninvoiceid.returninvoiceid}"


class ReturnCreditAdjustment(models.Model):
    purchase_invoice = models.ForeignKey(
        InvoiceMaster,
        on_delete=models.CASCADE,
        related_name='applied_return_credits',
    )
    return_invoice = models.ForeignKey(
        ReturnInvoiceMaster,
        on_delete=models.CASCADE,
        related_name='credit_adjustments',
    )
    amount = models.FloatField()
    adjustment_date = models.DateField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['purchase_invoice', 'return_invoice'],
                name='unique_return_credit_per_purchase_invoice',
            ),
            models.CheckConstraint(
                check=models.Q(amount__gt=0),
                name='return_credit_adjustment_amount_positive',
            ),
        ]

    def __str__(self):
        return (
            f"Return credit {self.amount} from "
            f"{self.return_invoice_id} applied to "
            f"{self.purchase_invoice.invoice_no}"
        )


class ReturnPurchaseMaster(models.Model):
    returnpurchaseid=models.BigAutoField(primary_key=True, auto_created=True)
    returninvoiceid=models.ForeignKey(ReturnInvoiceMaster, on_delete=models.CASCADE, default=1) 
    returnproduct_supplierid=models.ForeignKey(SupplierMaster, on_delete=models.CASCADE)
    returnproductid=models.ForeignKey(ProductMaster, on_delete=models.CASCADE)
    returnproduct_batch_no=models.CharField(max_length=20)
    returnproduct_expiry=models.DateField(help_text="Expiry date")
    returnproduct_MRP=models.FloatField(default=0.0)  
    returnproduct_purchase_rate=models.FloatField()  
    returnproduct_quantity=models.FloatField()
    returnproduct_discount=models.FloatField(default=0.0, help_text='Percentage discount applied on the returned item')
    returnproduct_free_qty=models.FloatField(default=0.0, help_text='Free quantity returned')
    returnproduct_cgst=models.FloatField(default=2.5)
    returnproduct_sgst=models.FloatField(default=2.5)
    returntotal_amount=models.FloatField(default=0.0)
    return_reason=models.CharField(max_length=200, blank=True, null=True)
    returnpurchase_entry_date=models.DateField(default=timezone.now)
    
    def __str__(self):
        return f"Return: {self.returnproductid.product_name} - {self.returnproduct_batch_no} - {self.returnproduct_quantity}"

class ReturnSalesInvoiceMaster(models.Model):
    WHOLE_DISCOUNT_CHOICES = [
        ('flat', 'Flat'),
        ('percentage', 'Percentage'),
    ]

    return_sales_invoice_no=models.CharField(primary_key=True, max_length=20)
    return_sales_invoice_date=models.DateField(null=False, blank=False)
    return_sales_customerid=models.ForeignKey(CustomerMaster, on_delete=models.CASCADE)
    return_sales_charges=models.FloatField(default=0)
    transport_charges=models.FloatField(default=0)
    whole_discount_amount=models.FloatField(default=0.0)
    whole_discount_type=models.CharField(max_length=20, choices=WHOLE_DISCOUNT_CHOICES, default='percentage')
    total_tax=models.FloatField(null=True, blank=True, default=0.0)
    sales_invoice_no = models.ForeignKey(SalesMaster, on_delete=models.CASCADE, related_name='returns',null=True)
    return_sales_invoice_total=models.FloatField(null=False, blank=False)
    return_sales_invoice_paid=models.FloatField(null=False, blank=False, default=0)
    credit_note_issued=models.BooleanField(default=True)
    created_at=models.DateTimeField(default=timezone.now)
    
    def __str__(self):
        return f"Sales Return Invoice #{self.return_sales_invoice_no} - {self.return_sales_customerid.customer_name}"
    
    @property
    def balance_due(self):
        prefetched = getattr(self, '_prefetched_objects_cache', {}).get(
            'credit_adjustments'
        )
        adjusted = (
            sum(adjustment.amount for adjustment in prefetched)
            if prefetched is not None
            else self.credit_adjustments.aggregate(
                total=models.Sum('amount')
            )['total'] or 0
        )
        return max(
            0,
            self.return_sales_invoice_total - self.refund_paid - adjusted,
        )

    @property
    def refund_paid(self):
        prefetched = getattr(self, '_prefetched_objects_cache', {}).get(
            'return_sales_payments'
        )
        recorded = (
            sum(payment.return_sales_payment_amount for payment in prefetched)
            if prefetched is not None
            else self.return_sales_payments.aggregate(
                total=models.Sum('return_sales_payment_amount')
            )['total'] or 0
        )
        return max(self.return_sales_invoice_paid, recorded)

    @property
    def available_credit(self):
        if not self.credit_note_issued:
            return 0
        return self.balance_due

    @property
    def payment_status(self):
        if self.balance_due <= 0.01:
            if self.refund_paid > 0 and self.credit_note_issued:
                return 'Settled'
            if self.refund_paid > 0:
                return 'Refunded'
            if self.credit_note_issued:
                return 'Adjusted'
        if self.refund_paid > 0 and self.credit_note_issued:
            return 'Partially Refunded / Credit Available'
        if self.refund_paid > 0:
            return 'Partially Refunded'
        if self.credit_note_issued:
            return 'Credit Available'
        return 'Pending'

class ReturnSalesInvoicePaid(models.Model):
    return_sales_payment_id=models.BigAutoField(primary_key=True, auto_created=True)
    return_sales_ip_invoice_no=models.ForeignKey(
        ReturnSalesInvoiceMaster,
        on_delete=models.CASCADE,
        related_name='return_sales_payments',
    )
    return_sales_payment_date=models.DateTimeField(default=timezone.now)
    return_sales_payment_amount=models.FloatField()
    return_sales_payment_mode=models.CharField(max_length=30, default='NA')
    return_sales_payment_ref_no=models.CharField(max_length=30,default='NA')
    
    def __str__(self):
        return f"Return Payment of {self.return_sales_payment_amount} for Return Sales Invoice #{self.return_sales_ip_invoice_no.return_sales_invoice_no}"

class ReturnSalesMaster(models.Model):
    RETURN_REASON_CHOICES = [
        ('', 'Select Reason'),
        ('non_moving', 'Non Moving'),
        ('breakage', 'Breakage'),
        ('expiry', 'Expiry'),
    ]
    
    return_sales_id=models.BigAutoField(primary_key=True, auto_created=True)
    return_sales_invoice_no=models.ForeignKey(ReturnSalesInvoiceMaster, on_delete=models.CASCADE)
    return_customerid=models.ForeignKey(CustomerMaster, on_delete=models.CASCADE)
    return_productid=models.ForeignKey(ProductMaster, on_delete=models.CASCADE)
    return_product_name=models.CharField(max_length=200, default='NA')
    return_product_company=models.CharField(max_length=200, blank=True, default='NA')
    return_product_packing=models.CharField(max_length=20, blank=True, default='NA')
    return_product_batch_no=models.CharField(max_length=20)
    return_product_expiry=models.CharField(max_length=7, help_text="Format: MM-YYYY")
    return_product_MRP=models.FloatField(default=0.0)
    return_sale_rate=models.FloatField(default=0.0)
    return_sale_quantity=models.FloatField(default=0.0)
    return_sale_free_qty=models.FloatField(default=0.0, help_text='Free quantity returned')
    return_sale_scheme=models.FloatField(default=0.0)
    return_sale_discount=models.FloatField(default=0.0)
    return_sale_cgst=models.FloatField(default=0.0)
    return_sale_sgst=models.FloatField(default=0.0)
    return_sale_total_amount=models.FloatField(default=0.0)
    return_reason=models.CharField(max_length=200, blank=True, null=True, choices=RETURN_REASON_CHOICES)
    return_sale_entry_date=models.DateTimeField(default=timezone.now)
    return_sale_calculation_mode=models.CharField(max_length=20, default='percentage', choices=[('percentage', 'Percentage')])
    
    def __str__(self):
        return f"Sales Return: {self.return_product_name} - {self.return_product_batch_no} - {self.return_sale_quantity}"

class SaleRateMaster(models.Model):
    productid=models.ForeignKey(ProductMaster, on_delete=models.CASCADE, db_index=True)
    product_batch_no=models.CharField(max_length=20, db_index=True)
    rate_A=models.FloatField(default=0.0)
    rate_B=models.FloatField(default=0.0)
    rate_C=models.FloatField(default=0.0)
    
    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['productid', 'product_batch_no'], name='unique_productid_product_batch_no')
        ]
        indexes = [
            models.Index(fields=['productid', 'product_batch_no'], name='idx_rate_prod_batch'),
        ]
        
    def __str__(self):
        return f"Batch Rates for {self.productid.product_name} - Batch {self.product_batch_no}"


class SupplierAdvance(models.Model):
    advance_id = models.BigAutoField(primary_key=True, auto_created=True)
    supplier = models.ForeignKey(SupplierMaster, on_delete=models.CASCADE, related_name='advances')
    origin_invoice = models.ForeignKey(
        InvoiceMaster, on_delete=models.CASCADE, null=True, blank=True,
        related_name='supplier_advances',
    )
    amount = models.FloatField(help_text='Remaining advance balance')
    payment_date = models.DateField(default=timezone.now)
    payment_mode = models.CharField(max_length=50, default='cash')
    reference_no = models.CharField(max_length=50, blank=True, default='')
    narration = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(default=timezone.now)

    def __str__(self):
        return f'Supplier Advance: {self.supplier.supplier_name} - Rs.{self.amount}'


class CustomerAdvance(models.Model):
    """Tracks advance/over-receipt received from customers"""
    advance_id = models.BigAutoField(primary_key=True, auto_created=True)
    customer = models.ForeignKey(CustomerMaster, on_delete=models.CASCADE, related_name='advances')
    amount = models.FloatField(help_text='Remaining advance balance')
    receipt_date = models.DateField(default=timezone.now)
    receipt_mode = models.CharField(max_length=50, default='cash')
    reference_no = models.CharField(max_length=50, blank=True, default='')
    narration = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(default=timezone.now)

    def __str__(self):
        return f'Customer Advance: {self.customer.customer_name} - Rs.{self.amount}'


class AdvanceLedger(models.Model):
    """Ledger entries for all advance transactions (creation + adjustments)"""
    ENTRY_TYPES = [
        ('advance_in', 'Advance Received'),
        ('adjusted', 'Adjusted Against Invoice'),
    ]
    PARTY_TYPES = [
        ('supplier', 'Supplier'),
        ('customer', 'Customer'),
    ]
    ledger_id = models.BigAutoField(primary_key=True, auto_created=True)
    party_type = models.CharField(max_length=10, choices=PARTY_TYPES)
    supplier = models.ForeignKey(SupplierMaster, on_delete=models.CASCADE, null=True, blank=True)
    supplier_advance = models.ForeignKey(
        SupplierAdvance, on_delete=models.CASCADE, null=True, blank=True,
        related_name='ledger_entries',
    )
    invoice_payment = models.ForeignKey(
        InvoicePaid, on_delete=models.CASCADE, null=True, blank=True,
        related_name='advance_ledger_entries',
    )
    customer = models.ForeignKey(CustomerMaster, on_delete=models.CASCADE, null=True, blank=True)
    customer_advance = models.ForeignKey(
        CustomerAdvance, on_delete=models.CASCADE, null=True, blank=True,
        related_name='ledger_entries',
    )
    entry_type = models.CharField(max_length=20, choices=ENTRY_TYPES)
    amount = models.FloatField()
    entry_date = models.DateField(default=timezone.now)
    invoice_ref = models.CharField(max_length=50, blank=True, default='', help_text='Invoice no if adjusted')
    narration = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-entry_date', '-ledger_id']

    def __str__(self):
        party = self.supplier or self.customer
        return f'{self.get_entry_type_display()} - {party} - Rs.{self.amount}'


class InvoiceSeries(models.Model):
    series_id = models.BigAutoField(primary_key=True, auto_created=True)
    series_name = models.CharField(max_length=10, unique=True)
    series_prefix = models.CharField(max_length=5, blank=True)
    current_number = models.IntegerField(default=1)
    is_active = models.BooleanField(default=True)
    created_date = models.DateTimeField(default=timezone.now)
    
    def __str__(self):
        return f"{self.series_name} (Current: {self.current_number})"
    
    def get_next_invoice_number(self):
        """Generate next invoice number for this series"""
        if self.series_prefix:
            invoice_no = f"{self.series_prefix}{self.current_number:07d}"
        else:
            invoice_no = f"{self.series_name}{self.current_number:07d}"
        
        # Increment counter
        self.current_number += 1
        self.save()
        
        return invoice_no
    
    class Meta:
        verbose_name_plural = "Invoice Series"

class Challan1(models.Model):
    challan_id = models.BigAutoField(primary_key=True, auto_created=True)
    challan_no = models.CharField(max_length=50, unique=True)
    challan_date = models.DateField(default=timezone.now)
    supplier = models.ForeignKey(SupplierMaster, on_delete=models.CASCADE)
    challan_total = models.FloatField(default=0.0)
    total_tax = models.FloatField(null=True, blank=True, default=None)
    transport_charges = models.FloatField(default=0.0)
    challan_paid = models.FloatField(default=0.0)
    whole_discount_amount = models.FloatField(default=0.0)
    challan_remark = models.TextField(default='None')
    is_invoiced = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    
    def __str__(self):
        return f"Challan #{self.challan_no} - {self.supplier.supplier_name}"
    
    class Meta:
        db_table = 'challan1'
        ordering = ['-challan_date', '-challan_id']

class SupplierChallanMaster(models.Model):
    challan_id = models.BigAutoField(primary_key=True, auto_created=True)
    product_suppliername = models.ForeignKey(SupplierMaster, on_delete=models.CASCADE)
    product_challan_id = models.ForeignKey(Challan1, on_delete=models.CASCADE)
    product_challan_no = models.CharField(max_length=50)
    product_id = models.ForeignKey(ProductMaster, on_delete=models.CASCADE)
    product_name = models.CharField(max_length=200)
    product_company = models.CharField(max_length=200)
    product_packing = models.CharField(max_length=20)
    product_batch_no = models.CharField(max_length=20)
    product_expiry = models.CharField(max_length=7, help_text="Format: MM-YYYY")
    product_mrp = models.FloatField()
    product_purchase_rate = models.FloatField()
    product_quantity = models.FloatField()
    product_free_qty = models.FloatField(default=0.0, help_text='Free quantity received')
    product_scheme = models.FloatField(default=0.0)
    product_discount = models.FloatField(default=0.0)
    product_transportation_charges = models.FloatField(default=0.0)
    actual_rate_per_qty = models.FloatField(default=0.0)
    product_actual_rate = models.FloatField(default=0.0)
    total_amount = models.FloatField(default=0.0)
    challan_entry_date = models.DateTimeField(default=timezone.now)
    cgst = models.FloatField(default=2.5)
    sgst = models.FloatField(default=2.5)
    challan_calculation_mode = models.CharField(max_length=10, default='flat')
    rate_a=models.FloatField(default=0.0, blank=True)
    rate_b=models.FloatField(default=0.0, blank=True)
    rate_c=models.FloatField(default=0.0, blank=True)
    
    def __str__(self):
        return f"{self.product_name} - {self.product_batch_no} - {self.product_quantity}"
    
    class Meta:
        db_table = 'supplier_challan_master'
        ordering = ['-challan_entry_date']

class SupplierChallanMaster2(models.Model):
    challan_id = models.BigAutoField(primary_key=True, auto_created=True)
    product_suppliername = models.ForeignKey(SupplierMaster, on_delete=models.CASCADE)
    product_challan_id = models.ForeignKey(Challan1, on_delete=models.CASCADE)
    product_challan_no = models.CharField(max_length=50)
    product_id = models.ForeignKey(ProductMaster, on_delete=models.CASCADE)
    product_name = models.CharField(max_length=200)
    product_company = models.CharField(max_length=200)
    product_packing = models.CharField(max_length=20)
    product_batch_no = models.CharField(max_length=20)
    product_expiry = models.CharField(max_length=7, help_text="Format: MM-YYYY")
    product_mrp = models.FloatField()
    product_purchase_rate = models.FloatField()
    product_quantity = models.FloatField()
    product_free_qty = models.FloatField(default=0.0, help_text='Free quantity received')
    product_scheme = models.FloatField(default=0.0)
    product_discount = models.FloatField(default=0.0)
    product_transportation_charges = models.FloatField(default=0.0)
    actual_rate_per_qty = models.FloatField(default=0.0)
    product_actual_rate = models.FloatField(default=0.0)
    total_amount = models.FloatField(default=0.0)
    challan_entry_date = models.DateTimeField(default=timezone.now)
    cgst = models.FloatField(default=2.5)
    sgst = models.FloatField(default=2.5)
    challan_calculation_mode = models.CharField(max_length=10, default='flat')
    rate_a=models.FloatField(default=0.0, blank=True)
    rate_b=models.FloatField(default=0.0, blank=True)
    rate_c=models.FloatField(default=0.0, blank=True)
    
    def __str__(self):
        return f"{self.product_name} - {self.product_batch_no} - {self.product_quantity}"
    
    class Meta:
        db_table = 'supplier_challan_master2'
        ordering = ['-challan_entry_date']

class ChallanSeries(models.Model):
    series_id = models.BigAutoField(primary_key=True, auto_created=True)
    series_name = models.CharField(max_length=10, unique=True)
    is_active = models.BooleanField(default=True)
    created_date = models.DateTimeField(default=timezone.now)
    
    def __str__(self):
        return self.series_name
    
    class Meta:
        verbose_name_plural = "Challan Series"

class CustomerChallan(models.Model):
    customer_challan_id = models.BigAutoField(primary_key=True, auto_created=True)
    customer_challan_no = models.CharField(max_length=50, unique=True)
    customer_challan_date = models.DateField(default=timezone.now)
    customer_name = models.ForeignKey(CustomerMaster, on_delete=models.CASCADE)
    challan_series = models.ForeignKey('ChallanSeries', on_delete=models.SET_NULL, null=True, blank=True)
    customer_transport_charges = models.FloatField(default=0.0)
    challan_total = models.FloatField(default=0.0)
    total_tax = models.FloatField(null=True, blank=True, default=None)
    whole_discount_amount = models.FloatField(default=0.0)
    challan_invoice_paid = models.FloatField(default=0.0)
    is_invoiced = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    
    def __str__(self):
        return f"Customer Challan #{self.customer_challan_no} - {self.customer_name.customer_name}"
    
    class Meta:
        db_table = 'customer_challan'
        ordering = ['-customer_challan_date', '-customer_challan_id']

class CustomerChallanMaster(models.Model):
    customer_challan_master_id = models.BigAutoField(primary_key=True, auto_created=True)
    customer_challan_id = models.ForeignKey(CustomerChallan, on_delete=models.CASCADE)
    customer_challan_no = models.CharField(max_length=50)
    customer_name = models.ForeignKey(CustomerMaster, on_delete=models.CASCADE)
    product_id = models.ForeignKey(ProductMaster, on_delete=models.CASCADE)
    product_name = models.CharField(max_length=200)
    product_company = models.CharField(max_length=200)
    product_packing = models.CharField(max_length=20)
    product_batch_no = models.CharField(max_length=20)
    product_expiry = models.CharField(max_length=7, help_text="Format: MM-YYYY")
    product_mrp = models.FloatField()
    sale_rate = models.FloatField()
    sale_quantity = models.FloatField()
    sale_free_qty = models.FloatField(default=0.0, help_text='Free quantity given')
    sale_discount = models.FloatField(default=0.0)
    sale_cgst = models.FloatField(default=2.5)
    sale_sgst = models.FloatField(default=2.5)
    sale_total_amount = models.FloatField()
    sales_entry_date = models.DateTimeField(default=timezone.now)
    rate_applied = models.CharField(max_length=10, blank=True, default='NA')
    sale_calculation_mode = models.CharField(max_length=10, default='flat')
    
    def __str__(self):
        return f"{self.product_name} - {self.product_batch_no} - {self.sale_quantity}"
    
    class Meta:
        db_table = 'customer_challan_master'
        ordering = ['-sales_entry_date']

class CustomerChallanMaster2(models.Model):
    customer_challan_master_id = models.BigAutoField(primary_key=True, auto_created=True)
    customer_challan_id = models.ForeignKey(CustomerChallan, on_delete=models.CASCADE)
    customer_challan_no = models.CharField(max_length=50)
    customer_name = models.ForeignKey(CustomerMaster, on_delete=models.CASCADE)
    product_id = models.ForeignKey(ProductMaster, on_delete=models.CASCADE)
    product_name = models.CharField(max_length=200)
    product_company = models.CharField(max_length=200)
    product_packing = models.CharField(max_length=20)
    product_batch_no = models.CharField(max_length=20)
    product_expiry = models.CharField(max_length=7, help_text="Format: MM-YYYY")
    product_mrp = models.FloatField()
    sale_rate = models.FloatField()
    sale_quantity = models.FloatField()
    sale_free_qty = models.FloatField(default=0.0, help_text='Free quantity given')
    sale_discount = models.FloatField(default=0.0)
    sale_cgst = models.FloatField(default=2.5)
    sale_sgst = models.FloatField(default=2.5)
    sale_total_amount = models.FloatField()
    sales_entry_date = models.DateTimeField(default=timezone.now)
    rate_applied = models.CharField(max_length=10, blank=True, default='NA')
    sale_calculation_mode = models.CharField(max_length=10, default='flat')
    
    def __str__(self):
        return f"{self.product_name} - {self.product_batch_no} - {self.sale_quantity}"
    
    class Meta:
        db_table = 'customer_challan_master2'
        ordering = ['-sales_entry_date']



# REMOVED: Sales Challan Invoice functionality
# class SalesChallanInvoice(models.Model):
#     sales_challan_invoice_id = models.BigAutoField(primary_key=True, auto_created=True)
#     invoice_no = models.CharField(max_length=50, unique=True)
#     invoice_date = models.DateField(default=timezone.now)
#     customer = models.ForeignKey(CustomerMaster, on_delete=models.CASCADE)
#     invoice_series = models.ForeignKey(InvoiceSeries, on_delete=models.SET_NULL, null=True, blank=True)
#     selected_challans = models.JSONField(default=list)  # Store challan IDs
#     invoice_total = models.FloatField(default=0.0)
#     invoice_paid = models.FloatField(default=0.0)
#     created_at = models.DateTimeField(default=timezone.now)
#     updated_at = models.DateTimeField(auto_now=True)
#     
#     def __str__(self):
#         return f"Sales Challan Invoice #{self.invoice_no} - {self.customer.customer_name}"
#     
#     @property
#     def balance_due(self):
#         return self.invoice_total - self.invoice_paid
#     
#     class Meta:
#         db_table = 'sales_challan_invoice'
#         ordering = ['-invoice_date', '-sales_challan_invoice_id']

# class SalesChallanInvoicePaid(models.Model):
#     payment_id = models.BigAutoField(primary_key=True, auto_created=True)
#     sales_challan_invoice = models.ForeignKey(SalesChallanInvoice, on_delete=models.CASCADE)
#     payment_date = models.DateField(default=timezone.now)
#     payment_amount = models.FloatField()
#     payment_method = models.CharField(max_length=30, default='Cash')
#     payment_reference = models.CharField(max_length=30, default='NA')
#     
#     def __str__(self):
#         return f"Payment of ₹{self.payment_amount} for Sales Challan Invoice #{self.sales_challan_invoice.invoice_no}"
#     
#     class Meta:
#         db_table = 'sales_challan_invoice_paid'
#         ordering = ['-payment_date']

class StockIssueMaster(models.Model):
    """Model for managing stock issues/adjustments"""
    ISSUE_TYPES = [
        ('damage', 'Damage'),
        ('expiry', 'Expiry'),
        ('theft', 'Theft'),
        ('loss', 'Loss'),
        ('adjustment', 'Stock Adjustment'),
        ('transfer', 'Transfer Out'),
        ('sample', 'Sample Given'),
        ('other', 'Other'),
    ]
    
    issue_id = models.BigAutoField(primary_key=True, auto_created=True)
    issue_no = models.CharField(max_length=20, unique=True)
    issue_date = models.DateField(default=timezone.now)
    issue_type = models.CharField(max_length=20, choices=ISSUE_TYPES)
    total_value = models.FloatField(default=0.0)
    remarks = models.TextField(blank=True, null=True)
    created_by = models.ForeignKey(Web_User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'stock_issue_master'
        ordering = ['-issue_date', '-issue_id']
    
    def __str__(self):
        return f"Stock Issue #{self.issue_no} - {self.get_issue_type_display()}"
    
    def save(self, *args, **kwargs):
        if not self.issue_no:
            # Generate issue number
            last_issue = StockIssueMaster.objects.order_by('-issue_id').first()
            if last_issue:
                last_num = int(last_issue.issue_no.split('SI')[-1])
                self.issue_no = f"SI{last_num + 1:06d}"
            else:
                self.issue_no = "SI000001"
        super().save(*args, **kwargs)

class StockIssueDetail(models.Model):
    """Detail model for stock issue items"""
    detail_id = models.BigAutoField(primary_key=True, auto_created=True)
    issue = models.ForeignKey(StockIssueMaster, on_delete=models.CASCADE, related_name='details')
    product = models.ForeignKey(ProductMaster, on_delete=models.CASCADE)
    batch_no = models.CharField(max_length=20)
    expiry_date = models.CharField(max_length=7, help_text="Format: MM-YYYY")
    quantity_issued = models.FloatField(validators=[MinValueValidator(0.01)])
    unit_rate = models.FloatField(default=0.0)
    total_amount = models.FloatField(default=0.0)
    remarks = models.TextField(blank=True, null=True)
    
    class Meta:
        db_table = 'stock_issue_detail'
        ordering = ['detail_id']
    
    def __str__(self):
        return f"{self.product.product_name} - Batch: {self.batch_no} - Qty: {self.quantity_issued}"
    
    def save(self, *args, **kwargs):
        self.total_amount = self.quantity_issued * self.unit_rate
        super().save(*args, **kwargs)



# ============================================
# CONTRA ENTRY MODULE - START
# ============================================
class ContraEntry(models.Model):
    """Model for Contra Entry - Fund transfer between Cash and Bank"""
    CONTRA_TYPES = [
        ('BANK_TO_CASH', 'Bank to Cash'),
        ('CASH_TO_BANK', 'Cash to Bank'),
    ]
    
    contra_id = models.BigAutoField(primary_key=True, auto_created=True)
    contra_no = models.CharField(max_length=20, unique=True)
    contra_date = models.DateField(default=timezone.now)
    contra_type = models.CharField(max_length=20, choices=CONTRA_TYPES)
    amount = models.FloatField(validators=[MinValueValidator(0.01)])
    from_account = models.CharField(max_length=100, help_text="Bank name or 'Cash'")
    to_account = models.CharField(max_length=100, help_text="Bank name or 'Cash'")
    reference_no = models.CharField(max_length=50, blank=True, null=True)
    narration = models.TextField(blank=True, null=True)
    created_by = models.ForeignKey(Web_User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'contra_entry'
        ordering = ['-contra_date', '-contra_id']
        verbose_name = 'Contra Entry'
        verbose_name_plural = 'Contra Entries'
    
    def __str__(self):
        return f"Contra #{self.contra_no} - {self.get_contra_type_display()} - ₹{self.amount}"
    
    def save(self, *args, **kwargs):
        if not self.contra_no:
            # Generate contra number
            last_contra = ContraEntry.objects.order_by('-contra_id').first()
            if last_contra:
                last_num = int(last_contra.contra_no.split('CE')[-1])
                self.contra_no = f"CE{last_num + 1:06d}"
            else:
                self.contra_no = "CE000001"
        super().save(*args, **kwargs)
# ============================================
# CONTRA ENTRY MODULE - END
# ============================================

# ============================================
# INVENTORY CACHE TABLES - START
# ============================================
class ProductInventoryCache(models.Model):
    """Cache table for product-level inventory summary"""
    product = models.OneToOneField(ProductMaster, on_delete=models.CASCADE, primary_key=True, related_name='inventory_cache')
    
    # Stock Summary
    total_stock = models.FloatField(default=0, db_index=True, help_text="Total stock across all batches")
    total_batches = models.IntegerField(default=0, help_text="Number of active batches")
    
    # Financial Summary
    avg_mrp = models.FloatField(default=0, help_text="Average MRP across batches")
    avg_purchase_rate = models.FloatField(default=0, help_text="Average purchase rate")
    total_stock_value = models.FloatField(default=0, help_text="Total stock value (stock × MRP)")
    
    # Status
    stock_status = models.CharField(max_length=50, db_index=True, default='out_of_stock', 
                                    help_text="in_stock, low_stock, out_of_stock")
    has_expired_batches = models.BooleanField(default=False, db_index=True)
    
    # Timestamps
    last_updated = models.DateTimeField(auto_now=True, db_index=True)
    
    class Meta:
        db_table = 'product_inventory_cache'
        indexes = [
            models.Index(fields=['stock_status', 'total_stock']),
            models.Index(fields=['has_expired_batches']),
        ]
    
    def __str__(self):
        return f"Cache: {self.product.product_name} - Stock: {self.total_stock}"

class BatchInventoryCache(models.Model):
    """Cache table for batch-level inventory details"""
    product = models.ForeignKey(ProductMaster, on_delete=models.CASCADE, related_name='batch_caches')
    batch_no = models.CharField(max_length=20, db_index=True)
    expiry_date = models.CharField(max_length=7, help_text="Format: MM-YYYY")
    
    # Stock Details
    current_stock = models.FloatField(default=0, db_index=True)
    current_free_qty = models.FloatField(default=0, help_text="Current free quantity in stock")
    total_stock = models.FloatField(default=0, help_text="Total stock (current_stock + current_free_qty)")
    mrp = models.FloatField(default=0)
    purchase_rate = models.FloatField(default=0)
    
    # Rates
    rate_a = models.FloatField(default=0)
    rate_b = models.FloatField(default=0)
    rate_c = models.FloatField(default=0)
    
    # Status
    is_expired = models.BooleanField(default=False, db_index=True)
    expiry_status = models.CharField(max_length=20, default='valid', 
                                     help_text="expired, expiring_soon, valid")
    
    # Timestamps
    last_updated = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'batch_inventory_cache'
        unique_together = [['product', 'batch_no', 'expiry_date']]
        indexes = [
            models.Index(fields=['product', 'current_stock']),
            models.Index(fields=['is_expired']),
            models.Index(fields=['expiry_date']),
            models.Index(fields=['batch_no']),
        ]
        ordering = ['expiry_date', 'batch_no']
    
    def __str__(self):
        return f"{self.product.product_name} - Batch: {self.batch_no} - Stock: {self.current_stock}"
# ============================================
# INVENTORY CACHE TABLES - END
# ============================================

# ============================================
# INVENTORY TRANSACTION TABLE - START
# ============================================
class InventoryTransaction(models.Model):
    """Single source of truth for all inventory movements"""
    
    TRANSACTION_TYPES = [
        ('PURCHASE', 'Purchase'),
        ('SALE', 'Sale'),
        ('PURCHASE_RETURN', 'Purchase Return'),
        ('SALES_RETURN', 'Sales Return'),
        ('SUPPLIER_CHALLAN', 'Supplier Challan'),
        ('CUSTOMER_CHALLAN', 'Customer Challan'),
        ('STOCK_ISSUE', 'Stock Issue'),
    ]
    
    REFERENCE_TYPES = [
        ('INVOICE', 'Invoice'),
        ('CHALLAN', 'Challan'),
        ('ISSUE', 'Stock Issue'),
    ]
    
    # Primary Key
    transaction_id = models.BigAutoField(primary_key=True, auto_created=True)
    
    # Product & Batch Info
    product = models.ForeignKey(ProductMaster, on_delete=models.CASCADE, db_index=True)
    batch_no = models.CharField(max_length=20, db_index=True)
    expiry_date = models.CharField(max_length=7, help_text="Format: MM-YYYY")
    
    # Transaction Details
    transaction_type = models.CharField(max_length=20, choices=TRANSACTION_TYPES, db_index=True)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, help_text="Positive for IN, Negative for OUT")
    free_quantity = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text="Free quantity")
    transaction_date = models.DateTimeField(default=timezone.now, db_index=True)
    
    # Reference Info
    reference_type = models.CharField(max_length=20, choices=REFERENCE_TYPES)
    reference_id = models.BigIntegerField(help_text="ID of source transaction")
    reference_number = models.CharField(max_length=50, help_text="Invoice/Challan/Issue number")
    
    # Financial Info
    rate = models.DecimalField(max_digits=10, decimal_places=2, help_text="Purchase/Sale rate per unit")
    mrp = models.DecimalField(max_digits=10, decimal_places=2)
    total_value = models.DecimalField(max_digits=12, decimal_places=2, help_text="quantity × rate")
    
    # Metadata
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(Web_User, on_delete=models.SET_NULL, null=True, blank=True)
    remarks = models.TextField(blank=True, null=True)
    
    class Meta:
        db_table = 'inventory_transaction'
        ordering = ['-transaction_date', '-transaction_id']
        indexes = [
            models.Index(fields=['product', 'batch_no'], name='idx_inv_product_batch'),
            models.Index(fields=['transaction_date'], name='idx_inv_date'),
            models.Index(fields=['transaction_type'], name='idx_inv_type'),
            models.Index(fields=['product', 'transaction_date'], name='idx_inv_product_date'),
            models.Index(fields=['reference_type', 'reference_id'], name='idx_inv_reference'),
            models.Index(fields=['product', 'batch_no', 'expiry_date'], name='idx_inv_prod_batch_exp'),
            models.Index(fields=['batch_no', 'expiry_date'], name='idx_inv_batch_expiry'),
            models.Index(fields=['product', 'quantity'], name='idx_inv_product_qty'),
        ]
    
    def __str__(self):
        return f"{self.transaction_type} - {self.product.product_name} - Batch: {self.batch_no} - Qty: {self.quantity}"
    
    def save(self, *args, **kwargs):
        # Auto-calculate total_value
        if self.quantity and self.rate:
            self.total_value = abs(self.quantity) * self.rate
        super().save(*args, **kwargs)
    
    @classmethod
    def get_batch_stock(cls, product_id, batch_no):
        """Get current stock for a specific batch"""
        from django.db.models import Sum
        result = cls.objects.filter(
            product_id=product_id,
            batch_no=batch_no
        ).aggregate(
            total_qty=Sum('quantity'),
            total_free_qty=Sum('free_quantity')
        )
        return {
            'stock': result['total_qty'] or 0,
            'free_stock': result['total_free_qty'] or 0,
            'total_stock': (result['total_qty'] or 0) + (result['total_free_qty'] or 0)
        }
    
    @classmethod
    def get_product_stock(cls, product_id):
        """Get total stock for a product across all batches"""
        from django.db.models import Sum
        result = cls.objects.filter(
            product_id=product_id
        ).aggregate(
            total_qty=Sum('quantity'),
            total_free_qty=Sum('free_quantity')
        )
        return {
            'stock': result['total_qty'] or 0,
            'free_stock': result['total_free_qty'] or 0,
            'total_stock': (result['total_qty'] or 0) + (result['total_free_qty'] or 0)
        }
    
    @classmethod
    def get_batch_wise_stock(cls, product_id):
        """Get batch-wise stock for a product"""
        from django.db.models import Sum, Max
        return cls.objects.filter(
            product_id=product_id
        ).values(
            'batch_no', 'expiry_date', 'mrp'
        ).annotate(
            total_qty=Sum('quantity'),
            total_free_qty=Sum('free_quantity'),
            last_rate=Max('rate')
        ).order_by('expiry_date', 'batch_no')

# ============================================
# INVENTORY TRANSACTION TABLE - END
# ============================================
