from django.db import migrations, models

from ._helpers import add_field_if_missing


def add_invoice_financial_year_if_missing(apps, schema_editor):
    add_field_if_missing(
        apps,
        schema_editor,
        'InvoiceMaster',
        'invoice_financial_year',
        models.PositiveIntegerField(null=True),
    )


def remove_legacy_invoice_constraint_if_present(apps, schema_editor):
    InvoiceMaster = apps.get_model('core', 'InvoiceMaster')
    constraint_name = 'unique_invoiceno_supplierid'

    with schema_editor.connection.cursor() as cursor:
        constraints = schema_editor.connection.introspection.get_constraints(
            cursor,
            InvoiceMaster._meta.db_table,
        )

    if constraint_name not in constraints:
        return

    constraint = next(
        constraint
        for constraint in InvoiceMaster._meta.constraints
        if constraint.name == constraint_name
    )
    schema_editor.remove_constraint(InvoiceMaster, constraint)


def populate_invoice_financial_year(apps, schema_editor):
    InvoiceMaster = apps.get_model('core', 'InvoiceMaster')
    invoices = InvoiceMaster.objects.only('invoiceid', 'invoice_date').iterator()
    for invoice in invoices:
        invoice.invoice_financial_year = (
            invoice.invoice_date.year
            if invoice.invoice_date.month >= 4
            else invoice.invoice_date.year - 1
        )
        invoice.save(update_fields=['invoice_financial_year'])


class Migration(migrations.Migration):

    dependencies = [
        ('core', '1050_add_whole_discount_to_invoice_master'),
    ]

    operations = [
        # Adopt the field if it was created manually or by a partially applied deployment.
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    add_invoice_financial_year_if_missing,
                    migrations.RunPython.noop,
                ),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='invoicemaster',
                    name='invoice_financial_year',
                    field=models.PositiveIntegerField(null=True),
                ),
            ],
        ),
        migrations.RunPython(
            populate_invoice_financial_year,
            migrations.RunPython.noop,
        ),
        migrations.AlterField(
            model_name='invoicemaster',
            name='invoice_financial_year',
            field=models.PositiveIntegerField(),
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    remove_legacy_invoice_constraint_if_present,
                    migrations.RunPython.noop,
                ),
            ],
            state_operations=[
                migrations.RemoveConstraint(
                    model_name='invoicemaster',
                    name='unique_invoiceno_supplierid',
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name='invoicemaster',
            constraint=models.UniqueConstraint(
                fields=('invoice_no', 'supplierid', 'invoice_financial_year'),
                name='unique_supplier_invoice_fy',
            ),
        ),
    ]
