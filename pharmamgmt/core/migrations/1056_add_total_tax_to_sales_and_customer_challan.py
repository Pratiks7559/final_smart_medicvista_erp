from django.db import migrations, models

from ._helpers import add_field_if_missing


def add_sales_invoice_total_tax_if_missing(apps, schema_editor):
    add_field_if_missing(
        apps,
        schema_editor,
        'SalesInvoiceMaster',
        'total_tax',
        models.FloatField(blank=True, default=None, null=True),
    )


def add_customer_challan_total_tax_if_missing(apps, schema_editor):
    add_field_if_missing(
        apps,
        schema_editor,
        'CustomerChallan',
        'total_tax',
        models.FloatField(blank=True, default=None, null=True),
    )


class Migration(migrations.Migration):

    dependencies = [
        ('core', '1055_add_total_tax_to_challan1'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    add_sales_invoice_total_tax_if_missing,
                    migrations.RunPython.noop,
                ),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='salesinvoicemaster',
                    name='total_tax',
                    field=models.FloatField(blank=True, default=None, null=True),
                ),
            ],
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    add_customer_challan_total_tax_if_missing,
                    migrations.RunPython.noop,
                ),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='customerchallan',
                    name='total_tax',
                    field=models.FloatField(blank=True, default=None, null=True),
                ),
            ],
        ),
    ]
