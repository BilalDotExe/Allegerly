"""Add the Loans account (2300) to businesses seeded before it existed."""

from django.db import migrations


def seed(apps, schema_editor):
    from ledger.chart import seed_chart_of_accounts
    seed_chart_of_accounts(apps.get_model('ledger', 'Account'), using=schema_editor.connection.alias)


class Migration(migrations.Migration):

    dependencies = [
        ('ledger', '0002_seed_chart_of_accounts'),
    ]

    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
