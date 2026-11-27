from decimal import Decimal
import re

from django.db import migrations


def backfill_supplier_advance_links(apps, database):
    AdvanceLedger = apps.get_model('core', 'AdvanceLedger')
    InvoiceMaster = apps.get_model('core', 'InvoiceMaster')
    InvoicePaid = apps.get_model('core', 'InvoicePaid')
    SupplierAdvance = apps.get_model('core', 'SupplierAdvance')

    payments = InvoicePaid.objects.using(database).filter(
        payment_mode__iexact='Supplier Advance',
        supplier_advance__isnull=True,
    )
    for payment in payments.iterator():
        advances = list(SupplierAdvance.objects.using(database).filter(
            supplier_id=payment.ip_invoiceid.supplierid_id,
            reference_no=payment.payment_ref_no or '',
        )[:2])
        if len(advances) == 1:
            payment.supplier_advance_id = advances[0].pk
            payment.save(update_fields=['supplier_advance'])

    advance_entries = AdvanceLedger.objects.using(database).filter(
        party_type='supplier',
        entry_type='advance_in',
        supplier_advance__isnull=True,
    ).exclude(invoice_ref='')
    for entry in advance_entries.iterator():
        invoices = list(InvoiceMaster.objects.using(database).filter(
            supplierid_id=entry.supplier_id,
            invoice_no=entry.invoice_ref,
        )[:2])
        if len(invoices) != 1:
            continue

        invoice_phrase = re.compile(
            rf'Invoice\s+{re.escape(entry.invoice_ref)}(?!\d)',
            re.IGNORECASE,
        )
        advances = [
            advance
            for advance in SupplierAdvance.objects.using(database).filter(
                supplier_id=entry.supplier_id,
                payment_date=entry.entry_date,
                amount=entry.amount,
            )
            if invoice_phrase.search(advance.narration or '')
        ]
        if len(advances) != 1:
            continue

        advance = advances[0]
        advance.origin_invoice_id = invoices[0].pk
        advance.save(update_fields=['origin_invoice'])
        entry.supplier_advance_id = advance.pk
        entry.save(update_fields=['supplier_advance'])

    for payment in InvoicePaid.objects.using(database).filter(
        payment_mode__iexact='Supplier Advance',
        supplier_advance__isnull=False,
    ).iterator():
        adjustments = list(AdvanceLedger.objects.using(database).filter(
            party_type='supplier',
            supplier_id=payment.ip_invoiceid.supplierid_id,
            entry_type='adjusted',
            invoice_ref=payment.ip_invoiceid.invoice_no,
            entry_date=payment.payment_date,
            amount=payment.payment_amount,
            invoice_payment__isnull=True,
        )[:2])
        if len(adjustments) == 1:
            adjustments[0].supplier_advance_id = payment.supplier_advance_id
            adjustments[0].invoice_payment_id = payment.pk
            adjustments[0].save(update_fields=['supplier_advance', 'invoice_payment'])


def restore_orphaned_supplier_advances(apps, schema_editor):
    AdvanceLedger = apps.get_model('core', 'AdvanceLedger')
    InvoiceMaster = apps.get_model('core', 'InvoiceMaster')
    SupplierAdvance = apps.get_model('core', 'SupplierAdvance')
    database = schema_editor.connection.alias

    backfill_supplier_advance_links(apps, database)

    supplier_ids = AdvanceLedger.objects.using(database).filter(
        party_type='supplier',
        entry_type='adjusted',
        supplier_id__isnull=False,
    ).exclude(invoice_ref='').values_list('supplier_id', flat=True).distinct()

    for supplier_id in supplier_ids.iterator():
        entries = AdvanceLedger.objects.using(database).filter(
            party_type='supplier',
            supplier_id=supplier_id,
            entry_type='adjusted',
        ).exclude(invoice_ref='')
        orphaned_ids = []
        total = Decimal('0')
        restoration_date = None

        for entry in entries.iterator():
            if InvoiceMaster.objects.using(database).filter(
                supplierid_id=supplier_id,
                invoice_no=entry.invoice_ref,
            ).exists():
                continue
            orphaned_ids.append(entry.pk)
            total += Decimal(str(entry.amount or 0))
            if restoration_date is None or entry.entry_date < restoration_date:
                restoration_date = entry.entry_date

        if not orphaned_ids or total <= 0:
            continue

        AdvanceLedger.objects.using(database).filter(
            pk__in=orphaned_ids
        ).delete()
        SupplierAdvance.objects.using(database).create(
            supplier_id=supplier_id,
            amount=float(total),
            payment_date=restoration_date,
            payment_mode='cash',
            reference_no='',
            narration='Advance restored from applications to deleted purchase invoices',
        )


class Migration(migrations.Migration):

    dependencies = [
        ('core', '1064_advanceledger_invoice_payment_and_more'),
    ]

    operations = [
        migrations.RunPython(
            restore_orphaned_supplier_advances,
            migrations.RunPython.noop,
        ),
    ]
