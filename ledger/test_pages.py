"""Tests for the history replay, the journal checks and the Journal pages."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.permissions import GROUP_ADMIN
from . import posting
from .models import Account, JournalEntry
from .replay import check_journal, collect_events, replay_history
from .reports import previous_period
from .tests import LedgerBase, assert_trial_balance, entry_for, lines_of

D = Decimal

# Every hook the services call. Patching them out records documents with no
# journal entries, the way the app worked before the journal existed.
HOOKS = [
    'post_invoice_issued', 'post_invoice_voided', 'post_payment', 'post_credit_note', 'post_return_restock',
    'post_credit_applied', 'post_credit_refunded', 'post_goods_received', 'post_purchase_payment',
    'post_expense_report', 'post_production', 'post_damage', 'post_expiry', 'post_stock_adjustment',
]


def without_journal():
    patches = [mock.patch.object(posting, name, return_value=None) for name in HOOKS]
    for patch in patches:
        patch.start()
    return patches


def busy_month(test):
    """A month of everything: buying, making, selling, returns, credits, voids, losses, expenses."""
    from damages.services import log_damage
    from expenses.models import ExpenseLine, ExpenseReport
    from invoices.services import apply_credit, record_payment, refund_credit, void_invoice
    from inventory.services import adjust_stock
    from purchasing.models import PurchaseOrder, PurchaseOrderLine
    from purchasing.services import place_order, receive_goods, record_purchase_payment
    from returns.services import log_return

    po = PurchaseOrder.objects.create(vendor=test.vendor, order_date=date(2026, 5, 1), created_by=test.user,
                                      tax_percent=D('7.5'), shipping_cost=D('3.33'))
    oil = PurchaseOrderLine.objects.create(purchase_order=po, item_name='Oil', quantity=4, unit_cost=D('9.99'))
    place_order(po, test.user)
    receive_goods(po, date(2026, 5, 2), [{'po_line': oil, 'quantity': 3, 'unit_cost': D('9.99')}], test.user)
    receive_goods(po, date(2026, 5, 3), [{'po_line': oil, 'quantity': 1, 'unit_cost': D('9.99')}], test.user)
    record_purchase_payment(po, D('10.00'), 'cash', date(2026, 5, 3), test.user)

    test.stock_up(qty=30)
    invoice = test.issued_invoice(qty=7, price='3.33', tax='8.25')
    record_payment(invoice, D('10.00'), 'bank_transfer', date(2026, 5, 4), test.user)
    _, credit = log_return(invoice.lines.get(), 2, date(2026, 5, 5), test.user)
    apply_credit(credit, invoice, D('1.11'), test.user)
    refund_credit(credit, 'cash', date(2026, 5, 6), test.user)
    voided = test.issued_invoice(qty=1, price='4.99', tax='8.25')
    record_payment(voided, D('2.00'), 'cash', date(2026, 5, 6), test.user)
    void_invoice(voided, test.user, 'wrong customer')
    log_damage(test.soap, 1, date(2026, 5, 7), test.user)
    adjust_stock(test.soap, -1, 'lost', test.user)
    report = ExpenseReport.objects.create(name='Rent', report_date=date(2026, 5, 8), created_by=test.user,
                                          paid_from='owed')
    ExpenseLine.objects.create(report=report, category='Rent', amount=D('100.01'))
    posting.post_expense_report(report, test.user)   # what expenses.services.create_report does


class ReplayTests(LedgerBase):
    def test_replay_fills_the_journal_once_and_every_check_passes(self):
        patches = without_journal()
        try:
            busy_month(self)
        finally:
            for patch in patches:
                patch.stop()
        self.assertEqual(JournalEntry.objects.count(), 0)

        posted = replay_history()
        self.assertEqual(posted['invoice_issued'], 2)
        self.assertEqual(posted['goods_received'], 2)
        self.assertEqual(posted['invoice_voided'], 1)
        self.assertEqual(posted['expense_report'], 1)
        assert_trial_balance(self)
        for check in check_journal():
            self.assertTrue(check['ok'], check)

        count = JournalEntry.objects.count()
        self.assertEqual(sum(replay_history().values()), 0)
        self.assertEqual(JournalEntry.objects.count(), count)

    def test_replay_after_live_posting_adds_nothing(self):
        busy_month(self)
        count = JournalEntry.objects.count()
        self.assertEqual(sum(replay_history().values()), 0)
        self.assertEqual(JournalEntry.objects.count(), count)
        for check in check_journal():
            self.assertTrue(check['ok'], check)

    def test_dry_run_saves_nothing(self):
        patches = without_journal()
        try:
            self.stock_up()
        finally:
            for patch in patches:
                patch.stop()
        self.assertEqual(replay_history(dry_run=True)['production'], 1)
        self.assertEqual(JournalEntry.objects.count(), 0)

    def test_events_are_posted_oldest_first(self):
        self.stock_up()
        dates = [event[0] for event in collect_events()]
        self.assertEqual(dates, sorted(dates))

    def test_old_stock_without_a_cost_snapshot_uses_the_current_cost(self):
        movement = SimpleNamespace(quantity=-3, unit_cost=None, item=self.soap)
        self.assertEqual(posting.stock_value([movement]), D('6.00'))

    def test_void_that_restocks_more_than_was_sold_posts_the_difference(self):
        patches = without_journal()
        try:
            self.stock_up()
            invoice = self.issued_invoice(qty=1)
        finally:
            for patch in patches:
                patch.stop()
        # An old invoice whose issue never took stock out, but whose void put 1 back.
        restock = SimpleNamespace(quantity=1, unit_cost=D('2.00'), item=self.soap)
        posting.post_invoice_voided(invoice, restock_movements=[restock])
        self.assertEqual(lines_of(entry_for(invoice, 'void_stock_difference')),
                         [('inventory', D('2.00'), D('0.00')), ('inventory_adjustments', D('0.00'), D('2.00'))])

    def test_checks_catch_a_mismatch(self):
        self.stock_up()
        from inventory.services import create_stock_movement
        create_stock_movement(self.soap, 'adjustment', 5, 'found, no journal', self.user)
        failed = [check['label'] for check in check_journal() if not check['ok']]
        self.assertEqual(failed, ['Inventory matches stock on hand'])

    def test_commands_run(self):
        from io import StringIO
        from django.core.management import call_command, CommandError
        with self.assertRaises(CommandError):
            call_command('post_history', stdout=StringIO())


class PreviousPeriodTests(TestCase):
    def test_whole_months_compare_with_the_same_dates_earlier(self):
        self.assertEqual(previous_period(date(2026, 12, 1), date(2026, 12, 20)), (date(2026, 11, 1), date(2026, 11, 20)))
        self.assertEqual(previous_period(date(2026, 1, 1), date(2026, 12, 20)), (date(2025, 1, 1), date(2025, 12, 20)))
        self.assertEqual(previous_period(date(2026, 11, 1), date(2026, 11, 30)), (date(2026, 10, 1), date(2026, 10, 31)))
        self.assertEqual(previous_period(date(2026, 3, 1), date(2026, 3, 31)), (date(2026, 2, 1), date(2026, 2, 28)))

    def test_other_periods_compare_with_the_days_just_before(self):
        self.assertEqual(previous_period(date(2026, 5, 10), date(2026, 5, 19)), (date(2026, 4, 30), date(2026, 5, 9)))


class JournalPageTests(LedgerBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_only_the_owner_can_open_any_journal_page(self):
        admin = User.objects.create_user('manager', password='pw')
        admin.groups.add(Group.objects.get(name=GROUP_ADMIN))
        self.client.force_login(admin)
        account = Account.objects.get(key='cash')
        entry = posting.post_entry(date=date(2026, 1, 1), memo='x', kind='manual',
                                   lines=[{'account': 'cash', 'debit': 1}, {'account': 'capital', 'credit': 1}])
        urls = [reverse('ledger:journal'), reverse('ledger:entry_create'),
                reverse('ledger:entry_detail', args=[entry.pk]), reverse('ledger:entry_reverse', args=[entry.pk]),
                reverse('ledger:accounts'), reverse('ledger:account_create'),
                reverse('ledger:account_ledger', args=[account.pk]), reverse('ledger:account_edit', args=[account.pk]),
                reverse('ledger:profit_loss'), reverse('ledger:balance_sheet'),
                reverse('ledger:trial_balance'), reverse('ledger:cash_summary')]
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 403, url)
        page = self.client.get(reverse('dashboard')).content.decode()
        self.assertNotIn('>Journal</span></a>', page)
        self.assertNotIn('Accounting', page)

    def test_owner_sees_the_accounting_group(self):
        page = self.client.get(reverse('dashboard')).content.decode()
        for label in ('Journal', 'Accounts', 'Statements'):
            self.assertIn(f'>{label}</span></a>', page)

    def test_journal_lists_entries_filters_and_exports(self):
        self.stock_up()
        self.issued_invoice()
        page = self.client.get(reverse('ledger:journal'))
        self.assertContains(page, 'Production batch')
        self.assertContains(page, 'Invoice INV-')
        filtered = self.client.get(reverse('ledger:journal'), {'kind': 'manual'})
        self.assertContains(filtered, 'No entries found')
        export = self.client.get(reverse('ledger:journal'), {'export': 'csv'})
        self.assertEqual(export['Content-Type'], 'text/csv')
        self.assertIn('1200,Inventory', export.content.decode())

    def test_entry_detail_links_its_document(self):
        self.stock_up()
        invoice = self.issued_invoice(qty=1)
        entry = entry_for(invoice, 'invoice_issued')
        page = self.client.get(reverse('ledger:entry_detail', args=[entry.pk]))
        self.assertContains(page, reverse('invoices:detail', args=[invoice.pk]))
        self.assertNotContains(page, 'Reverse entry')

    def test_manual_entry_from_a_template(self):
        page = self.client.get(reverse('ledger:entry_create'), {'template': 'investment'})
        self.assertContains(page, 'Owner investment')
        cash, capital = Account.objects.get(key='cash'), Account.objects.get(key='capital')
        response = self.client.post(reverse('ledger:entry_create') + '?template=investment', {
            'date': '2026-03-01', 'memo': 'Savings into the business', 'kind': 'manual',
            'lines-TOTAL_FORMS': '2', 'lines-INITIAL_FORMS': '0', 'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '1000',
            'lines-0-account': cash.pk, 'lines-0-debit': '500', 'lines-0-credit': '',
            'lines-1-account': capital.pk, 'lines-1-debit': '', 'lines-1-credit': '500',
        })
        entry = JournalEntry.objects.get(memo='Savings into the business')
        self.assertRedirects(response, reverse('ledger:entry_detail', args=[entry.pk]))
        self.assertEqual(entry.kind, 'manual')
        self.assertEqual(entry.created_by, self.user)
        self.assertEqual(lines_of(entry), [('capital', D('0.00'), D('500.00')), ('cash', D('500.00'), D('0.00'))])

    def test_unbalanced_manual_entry_is_refused(self):
        cash, capital = Account.objects.get(key='cash'), Account.objects.get(key='capital')
        response = self.client.post(reverse('ledger:entry_create'), {
            'date': '2026-03-01', 'memo': 'Typo', 'kind': 'manual',
            'lines-TOTAL_FORMS': '2', 'lines-INITIAL_FORMS': '0', 'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '1000',
            'lines-0-account': cash.pk, 'lines-0-debit': '500',
            'lines-1-account': capital.pk, 'lines-1-credit': '50',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'does not balance')
        self.assertFalse(JournalEntry.objects.exists())

    def test_opening_balances_kind_cannot_be_forged(self):
        cash, equity = Account.objects.get(key='cash'), Account.objects.get(key='opening_equity')
        data = {'date': '2026-01-01', 'memo': 'Start', 'kind': 'auto',
                'lines-TOTAL_FORMS': '2', 'lines-INITIAL_FORMS': '0', 'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '1000',
                'lines-0-account': cash.pk, 'lines-0-debit': '80', 'lines-1-account': equity.pk, 'lines-1-credit': '80'}
        self.client.post(reverse('ledger:entry_create'), data)
        self.assertEqual(JournalEntry.objects.get(memo='Start').kind, 'manual')
        data.update(memo='Opening', kind='opening')
        self.client.post(reverse('ledger:entry_create'), data)
        self.assertEqual(JournalEntry.objects.get(memo='Opening').kind, 'opening')

    def test_reverse_a_manual_entry_but_not_an_automatic_one(self):
        entry = posting.post_entry(date=date(2026, 1, 1), memo='Oops', kind='manual', user=self.user,
                                   lines=[{'account': 'cash', 'debit': 9}, {'account': 'capital', 'credit': 9}])
        self.client.post(reverse('ledger:entry_reverse', args=[entry.pk]), {'date': '2026-01-02', 'reason': 'typo'})
        reversal = entry.reversals.get()
        self.assertEqual(reversal.date, date(2026, 1, 2))
        self.assertEqual(posting.account_balance('cash'), D('0.00'))

        batch = self.stock_up()
        auto = entry_for(batch, 'production')
        self.client.post(reverse('ledger:entry_reverse', args=[auto.pk]), {'date': '2026-01-02'})
        self.assertFalse(auto.reversals.exists())

    def test_accounts_add_rename_and_protect_system_accounts(self):
        self.client.post(reverse('ledger:account_create'), {'code': '6500', 'name': 'Market stall fees',
                                                            'type': 'expense', 'is_active': 'on'})
        stall = Account.objects.get(code='6500')
        self.assertEqual(stall.type, 'expense')
        self.assertContains(self.client.get(reverse('ledger:accounts')), 'Market stall fees')

        cash = Account.objects.get(key='cash')
        self.client.post(reverse('ledger:account_edit', args=[cash.pk]),
                         {'code': '1000', 'name': 'Till', 'type': 'expense', 'description': ''})
        cash.refresh_from_db()
        self.assertEqual((cash.name, cash.type, cash.is_active), ('Till', 'asset', True))

        duplicate = self.client.post(reverse('ledger:account_create'), {'code': '6500', 'name': 'Again', 'type': 'expense'})
        self.assertContains(duplicate, 'already uses this code')

    def test_account_ledger_shows_a_running_balance(self):
        from invoices.services import record_payment
        self.stock_up()
        invoice = self.issued_invoice(qty=2, price='5.00', tax='0')
        record_payment(invoice, D('4.00'), 'cash', date(2026, 2, 2), self.user)
        ar = Account.objects.get(key='ar')
        page = self.client.get(reverse('ledger:account_ledger', args=[ar.pk]))
        balances = [line.balance for line in page.context['page_obj']]
        self.assertEqual(balances, [D('6.00'), D('10.00')])   # newest first
        export = self.client.get(reverse('ledger:account_ledger', args=[ar.pk]), {'export': 'csv'})
        self.assertIn('10.00', export.content.decode())

    def test_accounts_page_headings_and_descriptions(self):
        page = self.client.get(reverse('ledger:accounts'))
        for heading in ('Assets', 'Liabilities', 'Equity', 'Income', 'Expenses'):
            self.assertContains(page, f'>{heading}</h2>')
        self.assertNotContains(page, 'Liabilitys')
        self.assertNotContains(page, 'Equitys')
        self.assertContains(page, 'Refunds and credits for returned goods (reduces income)')
        cash = Account.objects.get(key='cash')
        self.assertContains(page, reverse('ledger:account_edit', args=[cash.pk]))

    def test_account_ledger_totals_debits_and_credits(self):
        from invoices.services import record_payment
        self.stock_up()
        invoice = self.issued_invoice(qty=2, price='5.00', tax='0')
        record_payment(invoice, D('4.00'), 'cash', date(2026, 2, 2), self.user)
        ar = Account.objects.get(key='ar')
        page = self.client.get(reverse('ledger:account_ledger', args=[ar.pk]))
        self.assertEqual(page.context['total_debit'], D('10.00'))
        self.assertEqual(page.context['total_credit'], D('4.00'))
        self.assertNotContains(page, '<span>Lines</span>')

    def test_back_links_sit_above_the_heading(self):
        entry = posting.post_entry(date=date(2026, 1, 1), memo='x', kind='manual',
                                   lines=[{'account': 'cash', 'debit': 1}, {'account': 'capital', 'credit': 1}])
        cash = Account.objects.get(key='cash')
        pages = [
            (reverse('ledger:entry_detail', args=[entry.pk]), 'Back to Journal'),
            (reverse('ledger:account_ledger', args=[cash.pk]), 'Back to Accounts'),
        ]
        for url, label in pages:
            html = self.client.get(url).content.decode()
            self.assertIn('page-back-top', html, url)
            self.assertLess(html.index(label), html.index('<h1'), url)
            self.assertEqual(html.count(label), 1, url)

    def test_statements_add_up(self):
        self.stock_up(qty=10)                                     # 10 x $2 into stock
        self.issued_invoice(qty=2, price='5.00', tax='10')        # $10 sales, $4 cost
        pl = self.client.get(reverse('ledger:profit_loss'), {'start_date': '2026-01-01', 'end_date': '2026-12-31'})
        report = pl.context['report']
        self.assertEqual(report['income']['total'], D('10.00'))
        self.assertEqual(report['gross']['amount'], D('10.00') - (D('4.00') - D('20.00')))

        bs = self.client.get(reverse('ledger:balance_sheet'), {'end_date': '2026-12-31'})
        self.assertTrue(bs.context['report']['balances'])
        self.assertEqual(bs.context['report']['total_assets'], D('11.00') + D('16.00'))

        tb = self.client.get(reverse('ledger:trial_balance'))
        self.assertTrue(tb.context['report']['balances'])
        self.assertContains(tb, 'Matches')

        for name in ('profit_loss', 'balance_sheet', 'trial_balance', 'cash_summary'):
            export = self.client.get(reverse(f'ledger:{name}'), {'export': 'csv'})
            self.assertEqual(export['Content-Type'], 'text/csv', name)

    def test_cash_summary_groups_money_in_and_out(self):
        from invoices.services import record_payment
        self.stock_up()
        invoice = self.issued_invoice(qty=2, price='5.00', tax='0')
        record_payment(invoice, D('10.00'), 'cash', date(2026, 2, 2), self.user)
        posting.post_entry(date=date(2026, 2, 3), memo='Drawing', kind='manual',
                           lines=[{'account': 'drawings', 'debit': 3}, {'account': 'cash', 'credit': 3}])
        page = self.client.get(reverse('ledger:cash_summary'), {'start_date': '2026-02-01', 'end_date': '2026-02-28'})
        report = page.context['report']
        self.assertEqual(report['rows_in'], [{'label': 'Customer payments', 'amount': D('10.00')}])
        self.assertEqual(report['rows_out'], [{'label': 'Owner, loans & transfers', 'amount': D('3.00')}])
        self.assertEqual(report['closing'], D('7.00'))


class OwnerIntegrationTests(LedgerBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_home_shows_money_and_live_journal_links(self):
        self.stock_up()
        page = self.client.get(reverse('dashboard'))
        self.assertContains(page, 'Money today')
        self.assertContains(page, reverse('ledger:journal'))
        self.assertContains(page, reverse('ledger:entry_create'))
        self.assertNotContains(page, 'Soon')
        tiles = {t['label']: t['value'] for t in page.context['money_tiles']}
        self.assertEqual(tiles['Stock value'], D('40.00'))

    def test_home_asks_for_opening_balances_while_cash_is_negative(self):
        from purchasing.models import PurchaseOrder
        posting.post_entry(date=date(2026, 1, 2), memo='Paid', kind='manual',
                           lines=[{'account': 'drawings', 'debit': 5}, {'account': 'cash', 'credit': 5}])
        self.assertContains(self.client.get(reverse('dashboard')), 'Opening balances')
        posting.post_entry(date=date(2026, 1, 1), memo='Start', kind='opening',
                           lines=[{'account': 'cash', 'debit': 50}, {'account': 'opening_equity', 'credit': 50}])
        self.assertNotContains(self.client.get(reverse('dashboard')), 'below zero in the journal')

    def test_journal_panel_on_documents_is_for_the_owner_only(self):
        from invoices.services import record_payment
        self.stock_up()
        invoice = self.issued_invoice(qty=2, price='5.00', tax='0')
        record_payment(invoice, D('4.00'), 'cash', date(2026, 2, 2), self.user)
        page = self.client.get(reverse('invoices:detail', args=[invoice.pk]))
        self.assertContains(page, 'In the journal')
        self.assertEqual(page.content.decode().count('href="/journal/entries/'), 2)

        admin = User.objects.create_user('manager', password='pw')
        admin.groups.add(Group.objects.get(name=GROUP_ADMIN))
        self.client.force_login(admin)
        self.assertNotContains(self.client.get(reverse('invoices:detail', args=[invoice.pk])), 'In the journal')
