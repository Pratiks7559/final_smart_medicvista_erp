from django.db import migrations, models

from ._helpers import add_field_if_missing


def add_total_tax_if_missing(apps, schema_editor):
    add_field_if_missing(
        apps,
        schema_editor,
        'Challan1',
        'total_tax',
        models.FloatField(blank=True, default=None, null=True),
    )


class Migration(migrations.Migration):

    dependencies = [
        ('core', '1054_add_total_tax_to_invoice_master'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    add_total_tax_if_missing,
                    migrations.RunPython.noop,
                ),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='challan1',
                    name='total_tax',
                    field=models.FloatField(blank=True, default=None, null=True),
                ),
            ],
        ),
    ]
