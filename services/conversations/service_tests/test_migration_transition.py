"""Atomic first-expansion gate, separate from actual PG migration proof."""
from django.db import migrations,models
from django.test import SimpleTestCase

from identity import migration_transition


class AtomicExpansionOperationTests(SimpleTestCase):
    def validate(self,operations,*,atomic=True,backwards=False):
        plan=migrations.Migration('owned_expansion','identity')
        plan.operations=operations;plan.atomic=atomic
        return migration_transition.validate_atomic_expansion([(plan,backwards)])

    def test_nullable_scalar_and_signed_historical_code_are_allowed(self):
        self.validate([migrations.AddField('workspace','label',models.CharField(max_length=100,null=True)),
            migrations.RunPython(lambda apps,editor:None)])

    def test_implicit_index_relation_default_and_required_fields_refuse(self):
        for field in (models.CharField(max_length=10,null=True,db_index=True),
                models.CharField(max_length=10,null=True,unique=True),
                models.CharField(max_length=10,null=True,default='value'),
                models.PositiveIntegerField(null=True),
                models.CharField(max_length=10,null=True,db_collation='unverified_collation'),
                models.CharField(max_length=10),
                models.ForeignKey('identity.Workspace',on_delete=models.CASCADE,null=True,db_index=False)):
            with self.subTest(field=repr(field)),self.assertRaises(ValueError):
                self.validate([migrations.AddField('workspace','extra',field)])

    def test_index_and_new_model_or_unobserved_state_operations_refuse(self):
        for operation in (migrations.AddIndex('workspace',models.Index(fields=['name'],name='owned_idx')),
                migrations.CreateModel('Unobserved',[('id',models.BigAutoField(primary_key=True))]),
                migrations.RemoveField('workspace','name'),
                migrations.SeparateDatabaseAndState()):
            with self.subTest(operation=type(operation).__name__),self.assertRaises(ValueError):
                self.validate([operation])

    def test_non_atomic_and_reverse_plans_have_separate_paths(self):
        for changes in ({'atomic':False},{'backwards':True}):
            with self.subTest(changes=changes),self.assertRaises(ValueError):self.validate([],**changes)
