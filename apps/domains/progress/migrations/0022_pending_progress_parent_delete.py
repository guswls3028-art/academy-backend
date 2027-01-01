"""Keep parent deletion compatible with an older ORM during rollout/rollback."""
from django.db import migrations


ACADEMY_MIGRATION_PHASE = "expand"


def set_parent_action(apps, schema_editor, *, cascade):
    connection = schema_editor.connection
    if connection.vendor != "postgresql":
        return
    model = apps.get_model("progress", "PendingHomeworkProgress")
    table = model._meta.db_table
    quote = schema_editor.quote_name
    changes = []
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '5s'")
        cursor.execute("SET LOCAL statement_timeout = '30s'")
        constraints = connection.introspection.get_constraints(cursor, table)
    for field_name in ("tenant", "session", "enrollment"):
        field = model._meta.get_field(field_name)
        parent = field.related_model._meta.db_table
        target = field.target_field.column
        name, = [
            quote(key) for key, info in constraints.items()
            if info["columns"] == [field.column] and info["foreign_key"] == (parent, target)
        ]
        action = "CASCADE" if cascade else "NO ACTION"
        changes.append(
            f"DROP CONSTRAINT {name}, ADD CONSTRAINT {name} "
            f"FOREIGN KEY ({quote(field.column)}) REFERENCES {quote(parent)} ({quote(target)}) "
            f"ON DELETE {action} DEFERRABLE INITIALLY DEFERRED"
        )
    schema_editor.execute(f"ALTER TABLE {quote(table)} " + ", ".join(changes))


def forward(apps, schema_editor):
    set_parent_action(apps, schema_editor, cascade=True)


def backward(apps, schema_editor):
    set_parent_action(apps, schema_editor, cascade=False)


class Migration(migrations.Migration):
    dependencies = [("progress", "0021_pending_homework_progress")]
    operations = [migrations.RunPython(forward, backward)]
