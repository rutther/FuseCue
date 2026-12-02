from django.db import migrations

LEDGER = 'pluginhost_pluginappliedmigration'
GENERATION = 'pluginhost_runtimegeneration'


def protect(apps, schema_editor):
    quote = schema_editor.quote_name
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute(f'CREATE TRIGGER {quote(LEDGER + "_sealed_rows")} BEFORE UPDATE OR DELETE ON {quote(LEDGER)} '
                              'FOR EACH ROW EXECUTE FUNCTION pluginhost_reject_record_mutation()')
        schema_editor.execute(f'CREATE TRIGGER {quote(LEDGER + "_sealed_truncate")} BEFORE TRUNCATE ON {quote(LEDGER)} '
                              'FOR EACH STATEMENT EXECUTE FUNCTION pluginhost_reject_record_mutation()')
        schema_editor.execute('''
            CREATE FUNCTION pluginhost_protect_generation_identity() RETURNS trigger
            LANGUAGE plpgsql AS $$ BEGIN
                IF NEW.artifact_map IS DISTINCT FROM OLD.artifact_map
                   OR NEW.parent_id IS DISTINCT FROM OLD.parent_id
                   OR (OLD.manifest_sha256 <> '' AND NEW.manifest_sha256 IS DISTINCT FROM OLD.manifest_sha256)
                   OR (OLD.migration_plan IS NOT NULL AND NEW.migration_plan IS DISTINCT FROM OLD.migration_plan)
                THEN RAISE EXCEPTION 'immutable plugin generation identity' USING ERRCODE='23000'; END IF;
                RETURN NEW;
            END $$
        ''')
        schema_editor.execute(f'CREATE TRIGGER pluginhost_generation_identity BEFORE UPDATE ON {quote(GENERATION)} '
                              'FOR EACH ROW EXECUTE FUNCTION pluginhost_protect_generation_identity()')
    elif schema_editor.connection.vendor == 'sqlite':
        for action in ('UPDATE', 'DELETE'):
            schema_editor.execute(f'CREATE TRIGGER {quote(LEDGER + "_sealed_" + action.lower())} BEFORE {action} ON {quote(LEDGER)} '
                                  "BEGIN SELECT RAISE(ABORT, 'immutable plugin record'); END")
        schema_editor.execute(f'''CREATE TRIGGER pluginhost_generation_identity BEFORE UPDATE ON {quote(GENERATION)}
            WHEN NEW.artifact_map IS NOT OLD.artifact_map OR NEW.parent_id IS NOT OLD.parent_id
              OR (OLD.manifest_sha256 <> '' AND NEW.manifest_sha256 IS NOT OLD.manifest_sha256)
              OR (OLD.migration_plan IS NOT NULL AND NEW.migration_plan IS NOT OLD.migration_plan)
            BEGIN SELECT RAISE(ABORT, 'immutable plugin generation identity'); END''')
    else:
        raise RuntimeError('Unsupported plugin host database')


def unprotect(apps, schema_editor):
    quote = schema_editor.quote_name
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute(f'DROP TRIGGER IF EXISTS pluginhost_generation_identity ON {quote(GENERATION)}')
        schema_editor.execute('DROP FUNCTION IF EXISTS pluginhost_protect_generation_identity()')
        for suffix in ('_sealed_rows', '_sealed_truncate'):
            schema_editor.execute(f'DROP TRIGGER IF EXISTS {quote(LEDGER + suffix)} ON {quote(LEDGER)}')
    elif schema_editor.connection.vendor == 'sqlite':
        schema_editor.execute('DROP TRIGGER IF EXISTS pluginhost_generation_identity')
        for suffix in ('_sealed_update', '_sealed_delete'):
            schema_editor.execute(f'DROP TRIGGER IF EXISTS {quote(LEDGER + suffix)}')


class Migration(migrations.Migration):
    dependencies = [('pluginhost', '0006_migration_protocol')]
    operations = [migrations.RunPython(protect, unprotect)]
