from decimal import Decimal
import re

from django.db import migrations


def remove_unused_advances_from_deleted_invoices(apps, schema_editor):
    AdvanceLedger = apps.get_model('core', 'AdvanceLedger')
    InvoiceMaster = apps.get_model('core', 'InvoiceMaster')
    SupplierAdvance = apps.get_model('core', 'SupplierAdvance')
    database = schema_editor.connection.alias

    source_entries = AdvanceLedger.objects.using(database).filter(
        party_type='supplier',
        entry_type='advance_in',
        supplier_id__isnull=False,
    ).exclude(invoice_ref='')

    for entry in source_entries.iterator():
        if InvoiceMaster.objects.using(database).filter(
            supplierid_id=entry.supplier_id,
            invoice_no=entry.invoice_ref,
        ).exists():
            continue

        invoice_phrase = re.compile(
            rf'Invoice\s+{re.escape(entry.invoice_ref)}(?!\d)',
            re.IGNORECASE,
        )
        matching_advances = [
            advance
            for advance in SupplierAdvance.objects.using(database).filter(
                supplier_id=entry.supplier_id,
                payment_date=entry.entry_date,
                amount=entry.amount,
                origin_invoice__isnull=True,
            )
            if invoice_phrase.search(advance.narration or '')
        ]
        if len(matching_advances) != 1:
            continue

        advance = matching_advances[0]
        if Decimal(str(advance.amount or 0)) != Decimal(str(entry.amount or 0)):
            continue
        if advance.applications.exists():
            continue

        entry.delete()
        advance.delete()


class Migration(migrations.Migration):

    dependencies = [
        ('core', '1065_restore_orphaned_supplier_advances'),
    ]

    operations = [
        migrations.RunPython(
            remove_unused_advances_from_deleted_invoices,
            migrations.RunPython.noop,
        ),
    ]
