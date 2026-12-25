"""Create the standard chart of accounts in every business database.

migrate_businesses runs this once per business, and create_business migrates
each new database, so every business gets the accounts without extra code.
"""

from django.db import migrations


def seed(apps, schema_editor):
    from ledger.chart import seed_chart_of_accounts
    seed_chart_of_accounts(apps.get_model('ledger', 'Account'), using=schema_editor.connection.alias)


class Migration(migrations.Migration):

    dependencies = [
        ('ledger', '0001_initial'),
    ]

    operations = [
        # Nothing to undo: the accounts go away with the table if 0001 is reversed.
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
