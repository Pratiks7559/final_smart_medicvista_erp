from django.db import migrations
from django.db.migrations.exceptions import IrreversibleError


def add_field_if_missing(apps, schema_editor, model_name, field_name, field):
    model = apps.get_model('core', model_name)
    table_name = model._meta.db_table

    with schema_editor.connection.cursor() as cursor:
        columns = schema_editor.connection.introspection.get_table_description(
            cursor,
            table_name,
        )

    if any(column.name == field_name for column in columns):
        return

    field.set_attributes_from_name(field_name)
    field.model = model
    schema_editor.add_field(model, field)


class CreateModelIfMissing(migrations.CreateModel):
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.name)
        with schema_editor.connection.cursor() as cursor:
            tables = {
                table.name
                for table in schema_editor.connection.introspection.get_table_list(cursor)
            }

        if model._meta.db_table not in tables:
            super().database_forwards(
                app_label,
                schema_editor,
                from_state,
                to_state,
            )

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        raise IrreversibleError(
            'This migration may have adopted a pre-existing table; '
            'refusing to drop it automatically.'
        )


class AddConstraintIfMissing(migrations.AddConstraint):
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.model_name)
        with schema_editor.connection.cursor() as cursor:
            constraints = schema_editor.connection.introspection.get_constraints(
                cursor,
                model._meta.db_table,
            )

        if self.constraint.name not in constraints:
            super().database_forwards(
                app_label,
                schema_editor,
                from_state,
                to_state,
            )

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        raise IrreversibleError(
            'This migration may have adopted a pre-existing constraint; '
            'refusing to remove it automatically.'
        )
