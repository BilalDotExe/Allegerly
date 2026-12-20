"""Filling the journal from history, and checking it against the rest of the app.

replay_history() walks every invoice, payment, return, delivery, expense... that
was recorded, oldest first, and posts each through the same functions the live
app uses (ledger/posting.py). Posting is idempotent, so running it again only
fills in what is missing.

check_journal() compares the journal with what the documents themselves say:
the trial balance must balance, and Receivables, Payables and Inventory must
match the invoice balances, PO balances and stock on hand.

Both work on the active business database: wrap calls in
businesses.db.business_context(business).
"""

from collections import Counter
from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db.models import Sum
from django.utils import timezone

from core.money import money
from . import posting
from .chart import seed_chart_of_accounts
from .models import Account, JournalEntry, JournalLine

# Within one day, post in the order things happen in real life: goods arrive and
# are made before they are sold, an invoice exists before it is paid, and so on.
_ORDER = [
    'goods_received', 'purchase_payment', 'production', 'stock_adjustment',
    'invoice_issued', 'payment', 'credit_note', 'return_restock', 'credit_applied',
    'credit_refunded', 'damage', 'expiry', 'expense_report', 'invoice_voided',
]
_RANK = {name: i for i, name in enumerate(_ORDER)}


def _day(dt):
    """A stored datetime as a local date (dates are passed through)."""
    if dt is None:
        return None
    if hasattr(dt, 'hour'):
        return timezone.localdate(dt) if timezone.is_aware(dt) else dt.date()
    return dt


def _movements_for(source, movement_type=None):
    from inventory.models import StockMovement
    movements = StockMovement.objects.filter(
        content_type=ContentType.objects.get_for_model(source), object_id=source.pk,
    ).select_related('item')
    if movement_type:
        movements = movements.filter(movement_type=movement_type)
    return list(movements)


def _void_dates():
    """invoice pk -> the day it was voided, from the audit log."""
    from audit.models import AuditLog
    dates = {}
    for row in AuditLog.objects.filter(action='invoice_voided', object_type='Invoice').order_by('timestamp'):
        if row.object_id and row.object_id.isdigit():
            dates.setdefault(int(row.object_id), _day(row.timestamp))
    return dates


def collect_events():
    """Every past event as (date, event name, pk, post function), oldest first."""
    from damages.models import DamageReport
    from expenses.models import ExpenseReport
    from inventory.models import ExpiryWriteOff, StockMovement
    from invoices.models import CreditApplication, CreditNote, Invoice, Payment
    from production.models import ProductionBatch
    from purchasing.models import GoodsReceipt, PurchasePayment
    from returns.models import ReturnRecord

    events = []

    def add(date, name, pk, post):
        events.append((date, _RANK[name], pk, name, post))

    void_dates = _void_dates()
    for invoice in Invoice.objects.exclude(status='draft').select_related('customer'):
        issued = invoice.issue_date or _day(invoice.created_at)
        add(issued, 'invoice_issued', invoice.pk,
            lambda inv=invoice, d=issued: posting.post_invoice_issued(
                inv, _movements_for(inv, 'sale'), date=d))
        if invoice.status == 'voided':
            voided = max(void_dates.get(invoice.pk) or _day(invoice.updated_at), issued)
            add(voided, 'invoice_voided', invoice.pk,
                lambda inv=invoice, d=voided: posting.post_invoice_voided(
                    inv, date=d, restock_movements=_movements_for(inv, 'adjustment')))

    for payment in Payment.objects.filter(is_voided=False).select_related('invoice__customer'):
        add(payment.payment_date, 'payment', payment.pk, lambda p=payment: posting.post_payment(p))

    for note in CreditNote.objects.select_related('customer', 'return_record'):
        made = note.return_record.date_returned if note.return_record else _day(note.created_at)
        add(made, 'credit_note', note.pk, lambda n=note, d=made: posting.post_credit_note(n, date=d))
        if note.is_refunded:
            applied = note.applications.aggregate(total=Sum('amount'))['total'] or Decimal('0')
            refunded = money(note.amount - applied)
            add(note.refund_date or made, 'credit_refunded', note.pk,
                lambda n=note, a=refunded: posting.post_credit_refunded(n, a))

    for record in ReturnRecord.objects.filter(is_restockable=True):
        for movement in _movements_for(record, 'return'):
            add(record.date_returned, 'return_restock', record.pk,
                lambda r=record, m=movement: posting.post_return_restock(r, m))

    for application in CreditApplication.objects.select_related('credit_note__customer', 'invoice'):
        day = _day(application.created_at)
        add(day, 'credit_applied', application.pk,
            lambda a=application, d=day: posting.post_credit_applied(a, date=d))

    for receipt in GoodsReceipt.objects.select_related('purchase_order__vendor'):
        add(receipt.received_date, 'goods_received', receipt.pk,
            lambda r=receipt: posting.post_goods_received(r))

    for payment in PurchasePayment.objects.select_related('purchase_order__vendor'):
        add(payment.payment_date, 'purchase_payment', payment.pk,
            lambda p=payment: posting.post_purchase_payment(p))

    for report in ExpenseReport.objects.all():
        add(report.report_date, 'expense_report', report.pk, lambda r=report: posting.post_expense_report(r))

    for batch in ProductionBatch.objects.all():
        for movement in _movements_for(batch, 'production'):
            add(batch.production_date, 'production', batch.pk,
                lambda b=batch, m=movement: posting.post_production(b, m))

    for report in DamageReport.objects.select_related('item'):
        for movement in _movements_for(report, 'damage'):
            add(report.date_reported, 'damage', report.pk,
                lambda r=report, m=movement: posting.post_damage(r, m))

    # Write-offs saved before the fix never moved stock, so they have nothing to post.
    for writeoff in ExpiryWriteOff.objects.select_related('item'):
        for movement in _movements_for(writeoff, 'expired'):
            add(writeoff.date_noticed, 'expiry', writeoff.pk,
                lambda w=writeoff, m=movement: posting.post_expiry(w, m))

    # Hand-made stock changes: movements that no document caused.
    for movement in StockMovement.objects.filter(content_type__isnull=True).select_related('item'):
        day = _day(movement.created_at)
        add(day, 'stock_adjustment', movement.pk,
            lambda m=movement, d=day: posting.post_stock_adjustment(m, date=d))

    events.sort(key=lambda e: (e[0], e[1], e[2]))
    return [(date, name, pk, post) for date, _rank, pk, name, post in events]


def replay_history(dry_run=False):
    """Post every past event that is not in the journal yet.

    Returns a Counter of event name -> entries newly written. With dry_run the
    work is done inside a transaction that is rolled back, so nothing is saved
    but the counts are real.
    """
    from businesses.db import atomic

    class _Rollback(Exception):
        pass

    posted = Counter()
    try:
        with atomic():
            seed_chart_of_accounts()
            for _date, name, _pk, post in collect_events():
                before = JournalEntry.objects.count()
                post()
                if JournalEntry.objects.count() > before:
                    posted[name] += 1
            if dry_run:
                raise _Rollback
    except _Rollback:
        pass
    return posted


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

def _ledger_balance(key):
    account = Account.objects.filter(key=key).first()
    return account.balance() if account else Decimal('0.00')


def _app_receivables():
    """What customers owe according to the invoices: balance due on live invoices,
    less money already taken on invoices that were later voided (the customer
    is owed that back, so it shows in Receivables as a credit)."""
    from invoices.models import CreditApplication, Invoice, Payment
    due = sum((inv.balance_due for inv in Invoice.objects.filter(status__in=['issued', 'paid'])), Decimal('0'))
    taken_on_voided = (
        (Payment.objects.filter(invoice__status='voided', is_voided=False)
         .aggregate(total=Sum('amount'))['total'] or Decimal('0'))
        + (CreditApplication.objects.filter(invoice__status='voided')
           .aggregate(total=Sum('amount'))['total'] or Decimal('0'))
    )
    return money(due - taken_on_voided)


def _app_payables():
    """What the business owes vendors for goods received, less what it has paid."""
    from purchasing.models import GoodsReceipt, PurchaseOrder, PurchasePayment
    received = Decimal('0')
    for receipt in GoodsReceipt.objects.prefetch_related('lines'):
        received += sum((line.line_total for line in receipt.lines.all()), Decimal('0'))
    for po in PurchaseOrder.objects.filter(receipts__isnull=False).distinct():
        received += money(po.tax_amount) + money(po.shipping_cost or 0)
    paid = PurchasePayment.objects.aggregate(total=Sum('amount'))['total'] or Decimal('0')
    return money(received - paid)


def _app_stock_value():
    """Stock on hand x cost price, over every item."""
    from inventory.models import Item
    total = Decimal('0')
    for item in Item.objects.all():
        total += item.current_stock() * item.cost_price
    return money(total)


def check_journal():
    """A list of check results: dicts with label, ledger, expected, ok and a note."""
    totals = JournalLine.objects.aggregate(debit=Sum('debit'), credit=Sum('credit'))
    debit = money(totals['debit'] or 0)
    credit = money(totals['credit'] or 0)
    checks = [{
        'label': 'Debits equal credits', 'ledger': debit, 'expected': credit, 'ok': debit == credit,
        'note': 'Every entry balances, so the whole journal must too.',
    }]

    # Customer credits that are still unused on the credit notes.
    from invoices.models import CreditNote
    open_credit = money(CreditNote.objects.filter(is_refunded=False).aggregate(
        total=Sum('remaining_amount'))['total'] or 0)

    for label, key, expected, note in [
        ('Receivables match invoices', 'ar', _app_receivables(),
         'Accounts receivable vs balance due on issued invoices.'),
        ('Payables match purchase orders', 'ap', _app_payables(),
         'Accounts payable vs goods received less vendor payments (expenses marked "owed" add to it).'),
        ('Customer credits match credit notes', 'customer_credits', open_credit,
         'Customer credits vs unused, unrefunded credit notes.'),
        ('Inventory matches stock on hand', 'inventory', _app_stock_value(),
         'Inventory vs stock on hand x cost price.'),
    ]:
        ledger = _ledger_balance(key)
        if key == 'ap':
            # Expenses marked "Not paid yet" are owed too, but to no purchase order.
            from expenses.models import ExpenseReport
            owed = sum((r.total for r in ExpenseReport.objects.filter(paid_from='owed')), Decimal('0'))
            expected = money(expected + owed)
        checks.append({'label': label, 'ledger': ledger, 'expected': expected,
                       'ok': ledger == expected, 'note': note})
    return checks


def journal_is_healthy():
    return all(check['ok'] for check in check_journal())
