from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from customers.models import Customer
from inventory.models import Item, StockMovement
from vendors.models import Vendor
from .chart import SYSTEM_ACCOUNTS, expense_account_for, seed_chart_of_accounts
from .models import Account, JournalEntry, JournalLine
from .posting import account_balance, post_entry, reverse_entry

D = Decimal


def lines_of(entry):
    """An entry's lines as a sorted list of (account key, debit, credit)."""
    return sorted(
        (line.account.key, line.debit, line.credit)
        for line in entry.lines.select_related('account')
    )


def entry_for(source, event):
    from django.contrib.contenttypes.models import ContentType
    return JournalEntry.objects.get(
        content_type=ContentType.objects.get_for_model(source), object_id=source.pk, event=event,
    )


def assert_trial_balance(test):
    totals = JournalLine.objects.aggregate(debit=Sum('debit'), credit=Sum('credit'))
    test.assertEqual(totals['debit'] or 0, totals['credit'] or 0)


class LedgerBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('owner', 'o@x.com', 'pw')
        self.customer = Customer.objects.create(first_name='Ann')
        self.vendor = Vendor.objects.create(name='Acme Supply')
        self.soap = Item.objects.create(sku='S1', name='Lavender Bar', cost_price=D('2.00'), sale_price=D('5.00'))

    def stock_up(self, item=None, qty=20):
        """Put stock on the shelf through production (posts Dr Inventory / Cr Production absorbed)."""
        from production.services import create_production_batch
        return create_production_batch(item or self.soap, qty, date(2026, 1, 1), self.user)

    def issued_invoice(self, qty=2, price='5.00', tax='10', issue_date=date(2026, 2, 1)):
        from invoices.models import Invoice, InvoiceLine
        from invoices.services import issue_invoice
        invoice = Invoice.objects.create(
            customer=self.customer, created_by=self.user, tax_percent=D(tax), issue_date=issue_date,
        )
        InvoiceLine.objects.create(invoice=invoice, item=self.soap, quantity=qty, unit_price=D(price))
        return issue_invoice(invoice, self.user)


class ChartTests(LedgerBase):
    def test_chart_is_seeded_by_the_migration(self):
        for key, code, name, type_ in SYSTEM_ACCOUNTS:
            account = Account.objects.get(key=key)
            self.assertEqual((account.code, account.name, account.type), (code, name, type_))
            self.assertTrue(account.is_system)

    def test_seeding_again_changes_nothing(self):
        count = Account.objects.count()
        seed_chart_of_accounts()
        self.assertEqual(Account.objects.count(), count)

    def test_expense_account_created_once_and_reused_case_insensitively(self):
        rent = expense_account_for('Rent')
        self.assertEqual((rent.code, rent.name, rent.key, rent.type), ('6010', 'Rent', 'expcat:rent', 'expense'))
        self.assertEqual(expense_account_for('  rENT ').pk, rent.pk)
        self.assertEqual(expense_account_for('office supplies').code, '6020')
        self.assertEqual(expense_account_for('').key, 'other_expenses')

    def test_account_with_lines_cannot_be_deleted(self):
        post_entry(date=date(2026, 1, 1), memo='x', kind='manual',
                   lines=[{'account': 'cash', 'debit': 5}, {'account': 'capital', 'credit': 5}])
        with self.assertRaises(ValidationError):
            Account.objects.get(key='cash').delete()


class EngineTests(LedgerBase):
    def lines(self, debit='10', credit='10'):
        return [{'account': 'cash', 'debit': D(debit)}, {'account': 'capital', 'credit': D(credit)}]

    def test_balanced_entry_is_posted_and_numbered(self):
        entry = post_entry(date=date(2026, 1, 1), memo='Owner puts money in', lines=self.lines(), kind='manual')
        self.assertEqual(entry.number, 'JE-000001')
        self.assertEqual(lines_of(entry), [('capital', D('0'), D('10.00')), ('cash', D('10.00'), D('0'))])
        self.assertEqual(account_balance('cash'), D('10.00'))
        self.assertEqual(account_balance('capital'), D('10.00'))
        second = post_entry(date=date(2026, 1, 2), memo='more', lines=self.lines('1', '1'), kind='manual')
        self.assertEqual(second.number, 'JE-000002')
        self.assertEqual(account_balance('cash', as_of=date(2026, 1, 1)), D('10.00'))

    def test_unbalanced_entry_rejected(self):
        with self.assertRaises(ValidationError):
            post_entry(date=date(2026, 1, 1), memo='bad', lines=self.lines('10', '9'))
        self.assertFalse(JournalEntry.objects.exists())

    def test_line_on_both_sides_or_negative_rejected(self):
        with self.assertRaises(ValidationError):
            post_entry(date=date(2026, 1, 1), memo='bad', lines=[
                {'account': 'cash', 'debit': 5, 'credit': 5}, {'account': 'capital', 'credit': 0},
            ])
        with self.assertRaises(ValidationError):
            post_entry(date=date(2026, 1, 1), memo='bad', lines=[
                {'account': 'cash', 'debit': -5}, {'account': 'capital', 'credit': -5},
            ])

    def test_zero_lines_dropped_and_single_line_rejected(self):
        entry = post_entry(date=date(2026, 1, 1), memo='ok', lines=self.lines() + [{'account': 'bank', 'debit': 0}])
        self.assertEqual(entry.lines.count(), 2)
        with self.assertRaises(ValidationError):
            post_entry(date=date(2026, 1, 1), memo='bad', lines=[{'account': 'cash', 'debit': 0},
                                                                 {'account': 'capital', 'credit': 0}])

    def test_inactive_account_rejected(self):
        Account.objects.filter(key='bank').update(is_active=False)
        with self.assertRaises(ValidationError):
            post_entry(date=date(2026, 1, 1), memo='bad', lines=[
                {'account': 'bank', 'debit': 1}, {'account': 'capital', 'credit': 1},
            ])

    def test_same_source_and_event_posts_only_once(self):
        first = post_entry(date=date(2026, 1, 1), memo='a', lines=self.lines(), source=self.soap, event='test')
        again = post_entry(date=date(2026, 1, 5), memo='b', lines=self.lines('99', '99'), source=self.soap, event='test')
        self.assertEqual(first.pk, again.pk)
        self.assertEqual(JournalEntry.objects.count(), 1)

    def test_entries_and_lines_are_append_only(self):
        entry = post_entry(date=date(2026, 1, 1), memo='a', lines=self.lines())
        line = entry.lines.first()
        for action in (entry.save, entry.delete, line.save, line.delete):
            with self.assertRaises(ValidationError):
                action()
        with self.assertRaises(ValidationError):
            JournalEntry.objects.update(memo='changed')
        with self.assertRaises(ValidationError):
            JournalLine.objects.all().delete()

    def test_reverse_entry_swaps_sides_once(self):
        entry = post_entry(date=date(2026, 1, 1), memo='a', lines=self.lines(), source=self.soap, event='test')
        reversal = reverse_entry(entry, date=date(2026, 1, 3))
        self.assertEqual(reversal.kind, 'reversal')
        self.assertEqual(reversal.reverses, entry)
        self.assertEqual(reversal.source, self.soap)
        self.assertEqual(lines_of(reversal), [('capital', D('10.00'), D('0')), ('cash', D('0'), D('10.00'))])
        self.assertEqual(account_balance('cash'), D('0.00'))
        with self.assertRaises(ValidationError):
            reverse_entry(entry)
        with self.assertRaises(ValidationError):
            reverse_entry(reversal)


class SalesPostingTests(LedgerBase):
    def setUp(self):
        super().setUp()
        self.stock_up()

    def test_production_posts_inventory_at_standard_cost(self):
        from production.models import ProductionBatch
        batch = ProductionBatch.objects.get()
        self.assertEqual(lines_of(entry_for(batch, 'production')), [
            ('inventory', D('40.00'), D('0')), ('production_absorbed', D('0'), D('40.00')),
        ])
        self.assertEqual(StockMovement.objects.get().unit_cost, D('2.00'))

    def test_issue_posts_sale_tax_and_cost_of_goods(self):
        invoice = self.issued_invoice(qty=2, price='5.00', tax='10')
        entry = entry_for(invoice, 'invoice_issued')
        self.assertEqual(entry.date, date(2026, 2, 1))
        self.assertEqual(lines_of(entry), [
            ('ar', D('11.00'), D('0')),
            ('cogs', D('4.00'), D('0')),
            ('inventory', D('0'), D('4.00')),
            ('sales', D('0'), D('10.00')),
            ('sales_tax', D('0'), D('1.00')),
        ])
        self.assertEqual(entry.lines.get(account__key='ar').customer, self.customer)

    def test_issue_without_tax_has_no_tax_line(self):
        invoice = self.issued_invoice(tax='0')
        keys = [key for key, _, _ in lines_of(entry_for(invoice, 'invoice_issued'))]
        self.assertNotIn('sales_tax', keys)

    def test_free_invoice_still_posts_cost_of_goods(self):
        invoice = self.issued_invoice(price='0', tax='0')
        self.assertEqual(lines_of(entry_for(invoice, 'invoice_issued')), [
            ('cogs', D('4.00'), D('0')), ('inventory', D('0'), D('4.00')),
        ])

    def test_issue_sets_issue_date_when_blank(self):
        invoice = self.issued_invoice(issue_date=None)
        invoice.refresh_from_db()
        self.assertEqual(invoice.issue_date, timezone.localdate())

    def test_payment_by_cash_and_by_bank(self):
        from invoices.services import record_payment
        invoice = self.issued_invoice()
        cash = record_payment(invoice, D('5.00'), 'cash', date(2026, 2, 3), self.user)
        cheque = record_payment(invoice, D('6.00'), 'cheque', date(2026, 2, 4), self.user)
        self.assertEqual(lines_of(entry_for(cash, 'payment')), [('ar', D('0'), D('5.00')), ('cash', D('5.00'), D('0'))])
        cheque_entry = entry_for(cheque, 'payment')
        self.assertEqual(lines_of(cheque_entry), [('ar', D('0'), D('6.00')), ('bank', D('6.00'), D('0'))])
        self.assertEqual(cheque_entry.date, date(2026, 2, 4))
        self.assertEqual(account_balance('ar'), D('0.00'))

    def test_void_reverses_the_issue_entry(self):
        from invoices.services import void_invoice
        invoice = self.issued_invoice()
        void_invoice(invoice, self.user, 'typo')
        reversal = entry_for(invoice, 'invoice_voided')
        self.assertEqual(reversal.reverses, entry_for(invoice, 'invoice_issued'))
        self.assertEqual(lines_of(reversal), [
            ('ar', D('0'), D('11.00')),
            ('cogs', D('0'), D('4.00')),
            ('inventory', D('4.00'), D('0')),
            ('sales', D('10.00'), D('0')),
            ('sales_tax', D('1.00'), D('0')),
        ])
        for key in ('ar', 'sales', 'sales_tax', 'cogs'):
            self.assertEqual(account_balance(key), D('0.00'))

    def test_restockable_return_posts_credit_and_restock(self):
        from returns.services import log_return
        invoice = self.issued_invoice()
        record, credit = log_return(invoice.lines.get(), 1, date(2026, 2, 10), self.user, is_restockable=True)
        credit_entry = entry_for(credit, 'credit_note')
        self.assertEqual(credit_entry.date, date(2026, 2, 10))
        self.assertEqual(lines_of(credit_entry), [
            ('customer_credits', D('0'), D('5.00')), ('sales_returns', D('5.00'), D('0')),
        ])
        self.assertEqual(lines_of(entry_for(record, 'return_restock')), [
            ('cogs', D('0'), D('2.00')), ('inventory', D('2.00'), D('0')),
        ])

    def test_unrestockable_return_posts_only_the_credit(self):
        from returns.services import log_return
        invoice = self.issued_invoice()
        record, credit = log_return(invoice.lines.get(), 1, date(2026, 2, 10), self.user, is_restockable=False)
        entry_for(credit, 'credit_note')
        self.assertFalse(JournalEntry.objects.filter(event='return_restock').exists())

    def test_return_refunded_directly_posts_the_refund(self):
        from returns.services import log_return
        invoice = self.issued_invoice()
        _, credit = log_return(invoice.lines.get(), 1, date(2026, 2, 10), self.user,
                               resolution='refund', refund_method='cash')
        credit.refresh_from_db()
        self.assertTrue(credit.is_refunded)
        self.assertEqual(credit.remaining_amount, D('0.00'))
        self.assertEqual(lines_of(entry_for(credit, 'credit_refunded')), [
            ('cash', D('0'), D('5.00')), ('customer_credits', D('5.00'), D('0')),
        ])
        self.assertEqual(account_balance('customer_credits'), D('0.00'))

    def test_credit_applied_moves_credit_to_receivable(self):
        from invoices.services import apply_credit
        from returns.services import log_return
        invoice = self.issued_invoice()
        _, credit = log_return(invoice.lines.get(), 1, date(2026, 2, 10), self.user)
        apply_credit(credit, invoice, D('3.00'), self.user)
        application = credit.applications.get()
        self.assertEqual(lines_of(entry_for(application, 'credit_applied')), [
            ('ar', D('0'), D('3.00')), ('customer_credits', D('3.00'), D('0')),
        ])

    def test_partly_applied_credit_refunds_its_remainder(self):
        from invoices.services import apply_credit, refund_credit
        from returns.services import log_return
        invoice = self.issued_invoice()
        _, credit = log_return(invoice.lines.get(), 2, date(2026, 2, 10), self.user)   # $10 credit
        apply_credit(credit, invoice, D('4.00'), self.user)
        refund_credit(credit, 'bank_transfer', date(2026, 2, 12), self.user)
        credit.refresh_from_db()
        self.assertTrue(credit.is_refunded)
        self.assertEqual(credit.remaining_amount, D('0.00'))
        entry = entry_for(credit, 'credit_refunded')
        self.assertEqual(entry.date, date(2026, 2, 12))
        self.assertEqual(lines_of(entry), [('bank', D('0'), D('6.00')), ('customer_credits', D('6.00'), D('0'))])
        self.assertEqual(account_balance('customer_credits'), D('0.00'))
        with self.assertRaises(ValidationError):
            refund_credit(credit, 'cash', date(2026, 2, 13), self.user)

    def test_refund_view_accepts_a_partly_applied_note(self):
        from invoices.services import apply_credit
        from returns.services import log_return
        invoice = self.issued_invoice()
        _, credit = log_return(invoice.lines.get(), 2, date(2026, 2, 10), self.user)
        apply_credit(credit, invoice, D('4.00'), self.user)
        self.client.force_login(self.user)
        url = reverse('invoices:credit_refund', args=[credit.pk])
        self.client.post(url, {'refund_method': 'cash', 'refund_date': '2026-02-12'})
        credit.refresh_from_db()
        self.assertTrue(credit.is_refunded)
        self.assertEqual(entry_for(credit, 'credit_refunded').total, D('6.00'))

    def test_refund_view_refuses_a_fully_used_note(self):
        from invoices.services import apply_credit
        from returns.services import log_return
        invoice = self.issued_invoice()
        _, credit = log_return(invoice.lines.get(), 1, date(2026, 2, 10), self.user)
        apply_credit(credit, invoice, D('5.00'), self.user)
        self.client.force_login(self.user)
        self.client.post(reverse('invoices:credit_refund', args=[credit.pk]),
                         {'refund_method': 'cash', 'refund_date': '2026-02-12'})
        credit.refresh_from_db()
        self.assertFalse(credit.is_refunded)


class StockPostingTests(LedgerBase):
    def setUp(self):
        super().setUp()
        self.stock_up(qty=20)

    def test_damage_posts_a_stock_loss(self):
        from damages.services import log_damage
        report = log_damage(self.soap, 3, date(2026, 3, 1), self.user)
        entry = entry_for(report, 'damage')
        self.assertEqual(entry.date, date(2026, 3, 1))
        self.assertEqual(lines_of(entry), [('inventory', D('0'), D('6.00')), ('stock_losses', D('6.00'), D('0'))])

    def test_expiry_view_takes_stock_out_and_posts_a_loss(self):
        from inventory.models import ExpiryWriteOff
        self.client.force_login(self.user)
        response = self.client.post(reverse('inventory:expiry_create'), {
            'item': self.soap.pk, 'quantity': 4, 'date_noticed': '2026-03-02', 'note': 'Batch 1',
        })
        self.assertRedirects(response, reverse('inventory:expiry_list'))
        writeoff = ExpiryWriteOff.objects.get()
        self.assertEqual(writeoff.created_by, self.user)
        self.assertEqual(self.soap.current_stock(), 16)
        self.assertEqual(lines_of(entry_for(writeoff, 'expiry')), [
            ('inventory', D('0'), D('8.00')), ('stock_losses', D('8.00'), D('0')),
        ])

    def test_expiry_view_refuses_more_than_in_stock(self):
        from inventory.models import ExpiryWriteOff
        self.client.force_login(self.user)
        response = self.client.post(reverse('inventory:expiry_create'), {
            'item': self.soap.pk, 'quantity': 99, 'date_noticed': '2026-03-02', 'note': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Not enough stock')
        self.assertFalse(ExpiryWriteOff.objects.exists())

    def test_expiry_view_keeps_the_dashboard_prefill(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('inventory:expiry_create'), {'item': self.soap.pk, 'batch': 'BATCH-000001'})
        form = response.context['form']
        self.assertEqual(form.initial['item'], self.soap.pk)
        self.assertEqual(form.initial['note'], 'Expired batch BATCH-000001')

    def test_adjustment_up_and_down(self):
        from inventory.services import adjust_stock
        found = adjust_stock(self.soap, 5, 'Count found extra', self.user)
        lost = adjust_stock(self.soap, -2, 'Count short', self.user)
        self.assertEqual(lines_of(entry_for(found, 'stock_adjustment')), [
            ('inventory', D('10.00'), D('0')), ('inventory_adjustments', D('0'), D('10.00')),
        ])
        self.assertEqual(lines_of(entry_for(lost, 'stock_adjustment')), [
            ('inventory', D('0'), D('4.00')), ('inventory_adjustments', D('4.00'), D('0')),
        ])

    def test_cost_price_change_revalues_stock_on_hand(self):
        self.client.force_login(self.user)
        url = reverse('inventory:edit', args=[self.soap.pk])
        data = {'sku': 'S1', 'name': 'Lavender Bar', 'description': '', 'cost_price': '2.50',
                'sale_price': '5.00', 'reorder_level': '10', 'is_active': 'on'}
        self.client.post(url, data)
        self.assertEqual(lines_of(entry_for(self.soap, 'revaluation:1')), [
            ('inventory', D('10.00'), D('0')), ('inventory_adjustments', D('0'), D('10.00')),
        ])
        self.client.post(url, {**data, 'cost_price': '1.50'})
        self.assertEqual(lines_of(entry_for(self.soap, 'revaluation:2')), [
            ('inventory', D('0'), D('20.00')), ('inventory_adjustments', D('20.00'), D('0')),
        ])
        # Inventory is now worth exactly stock x new cost.
        self.assertEqual(account_balance('inventory'), D('30.00'))
        self.client.post(url, {**data, 'cost_price': '1.50', 'name': 'Renamed'})
        self.assertEqual(JournalEntry.objects.filter(event__startswith='revaluation:').count(), 2)

    def test_no_revaluation_without_stock(self):
        from inventory.services import update_item
        from inventory.forms import ItemForm
        empty = Item.objects.create(sku='E1', name='Empty', cost_price=D('1'), sale_price=D('2'))
        form = ItemForm({'sku': 'E1', 'name': 'Empty', 'cost_price': '3', 'sale_price': '2',
                         'reorder_level': '1', 'is_active': 'on'}, instance=empty)
        self.assertTrue(form.is_valid(), form.errors)
        update_item(form, self.user)
        self.assertFalse(JournalEntry.objects.filter(event__startswith='revaluation:').exists())


class PurchasePostingTests(LedgerBase):
    def make_po(self):
        from purchasing.models import PurchaseOrder, PurchaseOrderLine
        from purchasing.services import place_order
        po = PurchaseOrder.objects.create(
            vendor=self.vendor, order_date=date(2026, 1, 1), created_by=self.user,
            tax_percent=D('10'), shipping_cost=D('5'),
        )
        self.flour = PurchaseOrderLine.objects.create(purchase_order=po, item_name='Flour', quantity=10, unit_cost=D('2.00'))
        self.sugar = PurchaseOrderLine.objects.create(purchase_order=po, item_name='Sugar', quantity=5, unit_cost=D('4.00'))
        place_order(po, self.user)
        return po

    def test_tax_and_shipping_go_on_the_first_delivery_only(self):
        from purchasing.services import receive_goods
        po = self.make_po()   # subtotal 40, tax 4, shipping 5
        first = receive_goods(po, date(2026, 1, 5), [{'po_line': self.flour, 'quantity': 4, 'unit_cost': D('2.00')}], self.user)
        entry = entry_for(first, 'goods_received')
        self.assertEqual(entry.date, date(2026, 1, 5))
        self.assertEqual(lines_of(entry), [
            ('ap', D('0'), D('17.00')),
            ('materials', D('4.00'), D('0')),
            ('materials', D('5.00'), D('0')),
            ('materials', D('8.00'), D('0')),
        ])
        self.assertEqual(entry.lines.get(account__key='ap').vendor, self.vendor)
        po.refresh_from_db()
        second = receive_goods(po, date(2026, 1, 6), [
            {'po_line': self.flour, 'quantity': 6, 'unit_cost': D('2.00')},
            {'po_line': self.sugar, 'quantity': 5, 'unit_cost': D('4.00')},
        ], self.user)
        self.assertEqual(lines_of(entry_for(second, 'goods_received')), [
            ('ap', D('0'), D('32.00')), ('materials', D('12.00'), D('0')), ('materials', D('20.00'), D('0')),
        ])
        # Fully received: what we owe in the books is the order total.
        po.refresh_from_db()
        self.assertEqual(account_balance('ap'), po.total)

    def test_purchase_payment(self):
        from purchasing.services import record_purchase_payment
        po = self.make_po()
        payment = record_purchase_payment(po, D('20.00'), 'bank_transfer', date(2026, 1, 7), self.user)
        entry = entry_for(payment, 'purchase_payment')
        self.assertEqual(lines_of(entry), [('ap', D('20.00'), D('0')), ('bank', D('0'), D('20.00'))])
        self.assertEqual(entry.lines.get(account__key='ap').vendor, self.vendor)


class ExpensePostingTests(LedgerBase):
    def form_data(self, lines, report=None, **header):
        data = {
            'name': 'Shop run', 'report_date': '2026-04-01', 'notes': '',
            'lines-TOTAL_FORMS': len(lines), 'lines-INITIAL_FORMS': sum(1 for line in lines if line[0]),
            'lines-MIN_NUM_FORMS': 0, 'lines-MAX_NUM_FORMS': 1000,
        }
        for i, (pk, description, category, amount) in enumerate(lines):
            data.update({
                f'lines-{i}-id': pk or '', f'lines-{i}-description': description,
                f'lines-{i}-category': category, f'lines-{i}-amount': amount,
            })
            if report:
                data[f'lines-{i}-report'] = report.pk
        data.update(header)
        return data

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def create(self, lines, **header):
        from expenses.models import ExpenseReport
        self.client.post(reverse('expenses:create'), self.form_data([(None, *line) for line in lines], **header))
        return ExpenseReport.objects.latest('id')

    def test_create_posts_one_line_per_expense_line(self):
        report = self.create([('Soap base', 'Supplies', '12.50'), ('Taxi', 'transport', '7.25'),
                              ('Nothing', 'Supplies', '0')])
        entry = entry_for(report, 'expense_report')
        self.assertEqual(entry.date, date(2026, 4, 1))
        self.assertEqual(lines_of(entry), [
            ('cash', D('0'), D('19.75')),
            ('expcat:supplies', D('12.50'), D('0')),
            ('expcat:transport', D('7.25'), D('0')),
        ])

    def test_paid_from_bank_or_owed(self):
        bank = self.create([('Power', 'Utilities', '30')], paid_from='bank')
        owed = self.create([('Power', 'Utilities', '30')], paid_from='owed')
        self.assertIn(('bank', D('0'), D('30.00')), lines_of(entry_for(bank, 'expense_report')))
        self.assertIn(('ap', D('0'), D('30.00')), lines_of(entry_for(owed, 'expense_report')))

    def test_zero_report_posts_nothing(self):
        report = self.create([('Free sample', 'Supplies', '0')])
        self.assertFalse(JournalEntry.objects.filter(object_id=report.pk, event__startswith='expense').exists())

    def test_edit_reverses_the_old_version_and_posts_the_new(self):
        report = self.create([('Soap base', 'Supplies', '12.50')])
        line = report.lines.get()
        url = reverse('expenses:edit', args=[report.pk])
        self.client.post(url, self.form_data([(line.pk, 'Soap base', 'Supplies', '20.00')], report=report,
                                             report_date='2026-04-03', paid_from='bank'))
        first = entry_for(report, 'expense_report')
        reversal = entry_for(report, f'expense_report_rev_{first.pk}')
        self.assertEqual(reversal.reverses, first)
        self.assertEqual(reversal.date, first.date)
        second = entry_for(report, 'expense_report_v2')
        self.assertEqual(second.date, date(2026, 4, 3))
        self.assertEqual(lines_of(second), [('bank', D('0'), D('20.00')), ('expcat:supplies', D('20.00'), D('0'))])
        # Net effect is exactly the new version.
        self.assertEqual(account_balance(expense_account_for('Supplies')), D('20.00'))
        self.assertEqual(account_balance('cash'), D('0.00'))
        self.assertEqual(account_balance('bank'), D('-20.00'))

        # A third version reverses the second, not the first again.
        self.client.post(url, self.form_data([(line.pk, 'Soap base', 'Supplies', '25.00')], report=report,
                                             report_date='2026-04-03', paid_from='bank'))
        entry_for(report, f'expense_report_rev_{second.pk}')
        self.assertEqual(entry_for(report, 'expense_report_v3').total, D('25.00'))
        self.assertEqual(account_balance(expense_account_for('Supplies')), D('25.00'))

    def test_edit_without_money_changes_posts_nothing(self):
        report = self.create([('Soap base', 'Supplies', '12.50')])
        line = report.lines.get()
        self.client.post(reverse('expenses:edit', args=[report.pk]),
                         self.form_data([(line.pk, 'Better description', 'Supplies', '12.50')], report=report,
                                        name='New name'))
        self.assertEqual(JournalEntry.objects.filter(event__startswith='expense_report').count(), 1)

    def test_edit_to_zero_just_reverses(self):
        report = self.create([('Soap base', 'Supplies', '12.50')])
        line = report.lines.get()
        self.client.post(reverse('expenses:edit', args=[report.pk]),
                         self.form_data([(line.pk, 'Soap base', 'Supplies', '0')], report=report))
        first = entry_for(report, 'expense_report')
        self.assertTrue(first.is_reversed)
        self.assertEqual(account_balance(expense_account_for('Supplies')), D('0.00'))


class TrialBalanceTests(LedgerBase):
    def test_books_balance_after_a_busy_month(self):
        from damages.services import log_damage
        from invoices.services import apply_credit, record_payment, refund_credit, void_invoice
        from inventory.services import adjust_stock
        from purchasing.models import PurchaseOrder, PurchaseOrderLine
        from purchasing.services import place_order, receive_goods, record_purchase_payment
        from returns.services import log_return

        po = PurchaseOrder.objects.create(vendor=self.vendor, order_date=date(2026, 5, 1), created_by=self.user,
                                          tax_percent=D('7.5'), shipping_cost=D('3.33'))
        oil = PurchaseOrderLine.objects.create(purchase_order=po, item_name='Oil', quantity=3, unit_cost=D('9.99'))
        place_order(po, self.user)
        receive_goods(po, date(2026, 5, 2), [{'po_line': oil, 'quantity': 3, 'unit_cost': D('9.99')}], self.user)
        record_purchase_payment(po, D('10.00'), 'cash', date(2026, 5, 3), self.user)

        self.stock_up(qty=30)
        invoice = self.issued_invoice(qty=7, price='3.33', tax='8.25')
        record_payment(invoice, D('10.00'), 'cash', date(2026, 5, 4), self.user)
        _, credit = log_return(invoice.lines.get(), 2, date(2026, 5, 5), self.user)
        apply_credit(credit, invoice, D('1.11'), self.user)
        refund_credit(credit, 'cheque', date(2026, 5, 6), self.user)
        voided = self.issued_invoice(qty=1, price='4.99', tax='8.25')
        void_invoice(voided, self.user, 'wrong customer')
        log_damage(self.soap, 1, date(2026, 5, 7), self.user)
        adjust_stock(self.soap, -1, 'lost', self.user)
        self.create_expense()

        assert_trial_balance(self)
        # Every entry balances on its own, too.
        for entry in JournalEntry.objects.all():
            totals = entry.lines.aggregate(debit=Sum('debit'), credit=Sum('credit'))
            self.assertEqual(totals['debit'], totals['credit'], entry)
        # Inventory in the books equals stock on hand at standard cost.
        self.assertEqual(account_balance('inventory'), self.soap.current_stock() * self.soap.cost_price)

    def create_expense(self):
        from expenses.models import ExpenseLine, ExpenseReport
        from ledger.posting import post_expense_report
        report = ExpenseReport.objects.create(name='Rent', report_date=date(2026, 5, 8), created_by=self.user)
        ExpenseLine.objects.create(report=report, category='Rent', amount=D('100.01'))
        post_expense_report(report, self.user)
