from django.db import migrations, models


ACADEMY_MIGRATION_PHASE = "expand"
ACADEMY_MIGRATION_REASON = "Mark new bulk attendance writes without changing existing status or memo data."


def install_status_guard(apps, schema_editor):
    # Older processes, QR and roster updates can write only status. A transition
    # away and back to PRESENT must never revive a previous batch's undo token.
    table = schema_editor.quote_name(apps.get_model("attendance", "Attendance")._meta.db_table)
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(f"""
            CREATE FUNCTION attendance_clear_present_batch() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                NEW.bulk_present_batch := NULL;
                RETURN NEW;
            END;
            $$;
            CREATE TRIGGER attendance_status_guard BEFORE UPDATE OF status ON {table}
            FOR EACH ROW WHEN (OLD.bulk_present_batch = NEW.bulk_present_batch AND OLD.status <> NEW.status)
            EXECUTE FUNCTION attendance_clear_present_batch();
        """)
    elif schema_editor.connection.vendor == "sqlite":
        schema_editor.execute(f"""
            CREATE TRIGGER attendance_status_guard AFTER UPDATE OF status ON {table}
            WHEN OLD.bulk_present_batch = NEW.bulk_present_batch AND OLD.status <> NEW.status
            BEGIN
                UPDATE {table} SET bulk_present_batch = NULL WHERE id = NEW.id;
            END;
        """)


def remove_status_guard(apps, schema_editor):
    table = schema_editor.quote_name(apps.get_model("attendance", "Attendance")._meta.db_table)
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(f"DROP TRIGGER attendance_status_guard ON {table}")
        schema_editor.execute("DROP FUNCTION attendance_clear_present_batch()")
    elif schema_editor.connection.vendor == "sqlite":
        schema_editor.execute("DROP TRIGGER attendance_status_guard")


class Migration(migrations.Migration):
    dependencies = [("attendance", "0007_class_attendance_alerts")]

    operations = [
        migrations.AddField(
            model_name="attendance",
            name="bulk_present_batch",
            field=models.UUIDField(editable=False, null=True),
        ),
        migrations.RunPython(install_status_guard, remove_status_guard),
    ]
