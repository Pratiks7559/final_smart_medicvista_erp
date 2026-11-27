from django.db import migrations


def cleanup_orphaned_customer_adjustments(apps, schema_editor):
    AdvanceLedger = apps.get_model('core', 'AdvanceLedger')
    SalesInvoiceMaster = apps.get_model('core', 'SalesInvoiceMaster')
    SalesInvoicePaid = apps.get_model('core', 'SalesInvoicePaid')

    stale_ids = []
    entries = AdvanceLedger.objects.using(schema_editor.connection.alias).filter(
        party_type='customer',
        entry_type='adjusted',
    ).select_related('customer')

    for entry in entries.iterator():
        if not entry.invoice_ref:
            stale_ids.append(entry.ledger_id)
            continue

        invoice_exists = SalesInvoiceMaster.objects.using(
            schema_editor.connection.alias
        ).filter(
            customerid=entry.customer_id,
            sales_invoice_no=entry.invoice_ref,
        ).exists()
        if not invoice_exists:
            stale_ids.append(entry.ledger_id)
            continue

        if entry.customer_advance_id is not None:
            continue

        payment_exists = SalesInvoicePaid.objects.using(
            schema_editor.connection.alias
        ).filter(
            sales_ip_invoice_no__customerid=entry.customer_id,
            sales_ip_invoice_no__sales_invoice_no=entry.invoice_ref,
            sales_payment_date=entry.entry_date,
            sales_payment_amount=entry.amount,
        ).exists()
        if not payment_exists:
            stale_ids.append(entry.ledger_id)

    if stale_ids:
        AdvanceLedger.objects.using(schema_editor.connection.alias).filter(
            ledger_id__in=stale_ids
        ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('core', '1069_advanceledger_customer_advance'),
    ]

    operations = [
        migrations.RunPython(
            cleanup_orphaned_customer_adjustments,
            migrations.RunPython.noop,
        ),
    ]
