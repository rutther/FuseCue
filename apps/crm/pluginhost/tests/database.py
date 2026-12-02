from django.db import connection
from sitecore.models import Site


class SiteSchemaMixin:
    """Supply the legacy unmanaged table only in isolated SQLite unit tests."""
    @classmethod
    def setUpClass(cls):
        cls.created_site = Site._meta.db_table not in connection.introspection.table_names()
        if cls.created_site:
            with connection.schema_editor() as editor:
                editor.create_model(Site)
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        if cls.created_site:
            with connection.schema_editor() as editor:
                editor.delete_model(Site)
