"""Immutable release identity and append-only lifecycle evidence."""
from django.db import migrations

TABLES = ('pluginhost_pluginartifact', 'pluginhost_pluginoperationevent')


def protect(apps, schema_editor):
    quote = schema_editor.quote_name
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute("""
            CREATE FUNCTION pluginhost_reject_record_mutation() RETURNS trigger
            LANGUAGE plpgsql AS $$ BEGIN
                RAISE EXCEPTION 'immutable plugin record' USING ERRCODE='23000';
            END $$
        """)
        for table in TABLES:
            schema_editor.execute(f'CREATE TRIGGER {quote(table + "_sealed_rows")} BEFORE UPDATE OR DELETE ON {quote(table)} '
                                  'FOR EACH ROW EXECUTE FUNCTION pluginhost_reject_record_mutation()')
            schema_editor.execute(f'CREATE TRIGGER {quote(table + "_sealed_truncate")} BEFORE TRUNCATE ON {quote(table)} '
                                  'FOR EACH STATEMENT EXECUTE FUNCTION pluginhost_reject_record_mutation()')
    elif schema_editor.connection.vendor == 'sqlite':
        for table in TABLES:
            for action in ('UPDATE', 'DELETE'):
                schema_editor.execute(f'CREATE TRIGGER {quote(table + "_sealed_" + action.lower())} '
                                      f'BEFORE {action} ON {quote(table)} BEGIN '
                                      "SELECT RAISE(ABORT, 'immutable plugin record'); END")
    else:
        raise RuntimeError('Unsupported plugin host database')


def unprotect(apps, schema_editor):
    quote = schema_editor.quote_name
    if schema_editor.connection.vendor == 'postgresql':
        for table in TABLES:
            for suffix in ('_sealed_rows', '_sealed_truncate'):
                schema_editor.execute(f'DROP TRIGGER IF EXISTS {quote(table + suffix)} ON {quote(table)}')
        schema_editor.execute('DROP FUNCTION IF EXISTS pluginhost_reject_record_mutation()')
    elif schema_editor.connection.vendor == 'sqlite':
        for table in TABLES:
            for action in ('update', 'delete'):
                schema_editor.execute(f'DROP TRIGGER IF EXISTS {quote(table + "_sealed_" + action)}')


class Migration(migrations.Migration):
    dependencies = [('pluginhost', '0002_lifecycle_journal')]
    operations = [migrations.RunPython(protect, unprotect)]
