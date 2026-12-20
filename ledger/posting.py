"""Writing journal entries: the general engine, then one function per business event.

The engine
----------
post_entry()     writes one balanced entry (or returns the existing one for
                 the same source + event, so posting twice is harmless).
reverse_entry()  cancels an entry with its mirror image.
account_balance() reads an account's balance.

The event hooks
---------------
Each post_<event>() is called by the service that records the event (for
example invoices.services.issue_invoice calls post_invoice_issued), inside that
service's transaction. If posting fails, the whole document is rolled back:
the books are never allowed to drift from the documents.

Stock is valued at standard cost: the item's cost price at the moment the
stock moved, saved on each StockMovement as unit_cost. When an amount works
out to zero, nothing is posted.

Event names (the `event` column) and their sources
--------------------------------------------------
invoice_issued      Invoice        Dr AR / Cr Sales / Cr Sales tax, Dr COGS / Cr Inventory
invoice_voided      Invoice        reversal of invoice_issued
void_stock_difference Invoice      Inventory vs Inventory adjustments, when a void restocks a different value
payment             Payment        Dr Cash or Bank / Cr AR
credit_note         CreditNote     Dr Sales returns / Cr Customer credits
return_restock      ReturnRecord   Dr Inventory / Cr COGS
credit_applied      CreditApplication  Dr Customer credits / Cr AR
credit_refunded     CreditNote     Dr Customer credits / Cr Cash or Bank
goods_received      GoodsReceipt   Dr Materials / Cr AP
purchase_payment    PurchasePayment    Dr AP / Cr Cash or Bank
expense_report      ExpenseReport  first version: Dr each category / Cr Cash, Bank or AP
expense_report_v<n> ExpenseReport  version n after an edit (n = 2, 3, ...)
expense_report_rev_<entry id>  ExpenseReport  reversal of an older version
production          ProductionBatch    Dr Inventory / Cr Production cost absorbed
damage              DamageReport   Dr Stock losses / Cr Inventory
expiry              ExpiryWriteOff Dr Stock losses / Cr Inventory
stock_adjustment    StockMovement  Inventory vs Inventory adjustments
revaluation:<n>     Item           Inventory vs Inventory adjustments, n-th cost change
"""

from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.utils import timezone

from businesses.db import atomic
from core.money import money, zero_money
from .models import Account, JournalEntry, JournalLine

# How a payment method maps to the account the money goes in or out of.
PAYMENT_METHOD_ACCOUNTS = {
    'cash': 'cash',
    'bank_transfer': 'bank',
    'cheque': 'bank',
}

# ExpenseReport.paid_from -> account credited.
PAID_FROM_ACCOUNTS = {
    'cash': 'cash',
    'bank': 'bank',
    'owed': 'ap',
}


def method_account(method):
    """'cash' -> 'cash'; 'bank_transfer' / 'cheque' -> 'bank'."""
    try:
        return PAYMENT_METHOD_ACCOUNTS[method]
    except KeyError:
        raise ValidationError(f'Unknown payment method "{method}".')


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------

def _resolve_account(account):
    """Accept an Account or a system key such as "cash"."""
    if isinstance(account, Account):
        return account
    try:
        return Account.objects.get(key=account)
    except Account.DoesNotExist:
        raise ValidationError(f'No account with key "{account}". Is the chart of accounts seeded?')


def _existing_entry(source, event):
    if source is None or not event:
        return None
    return JournalEntry.objects.filter(
        content_type=ContentType.objects.get_for_model(source), object_id=source.pk, event=event,
    ).first()


def _clean_lines(lines):
    """Round amounts, drop zero lines and check what is left. Returns the cleaned dicts."""
    cleaned = []
    for line in lines:
        debit = money(line.get('debit') or 0)
        credit = money(line.get('credit') or 0)
        if debit < 0 or credit < 0:
            raise ValidationError('Journal line amounts cannot be negative.')
        if debit and credit:
            raise ValidationError('A journal line is either a debit or a credit, not both.')
        if not debit and not credit:
            continue
        account = _resolve_account(line['account'])
        if not account.is_active:
            raise ValidationError(f'Account {account} is inactive.')
        cleaned.append({**line, 'account': account, 'debit': debit, 'credit': credit})

    if len(cleaned) < 2:
        raise ValidationError('A journal entry needs at least two non-zero lines.')
    total_debit = sum((line['debit'] for line in cleaned), zero_money())
    total_credit = sum((line['credit'] for line in cleaned), zero_money())
    if total_debit != total_credit:
        raise ValidationError(f'Journal entry does not balance: debits {total_debit}, credits {total_credit}.')
    return cleaned


@atomic
def post_entry(*, date, memo, lines, kind=JournalEntry.AUTO, event='', source=None, user=None, reverses=None):
    """Write one balanced journal entry and return it.

    `lines` is a list of dicts: {"account": Account or key, "debit": x} or
    {"account": ..., "credit": x}, plus optional "memo", "customer", "vendor".
    Zero lines are dropped. Raises ValidationError unless there are at least
    two lines, each on one side only, debits equal credits, and every account
    is active.

    If an entry for this source and event already exists, it is returned
    unchanged and nothing new is written.
    """
    existing = _existing_entry(source, event)
    if existing:
        return existing

    cleaned = _clean_lines(lines)
    entry = JournalEntry(
        date=date, memo=(memo or '')[:255], kind=kind, event=event,
        reverses=reverses, created_by=user,
    )
    if source is not None:
        entry.content_type = ContentType.objects.get_for_model(source)
        entry.object_id = source.pk
    entry.save()
    for line in cleaned:
        JournalLine.objects.create(
            entry=entry, account=line['account'], debit=line['debit'], credit=line['credit'],
            memo=(line.get('memo') or '')[:255],
            customer=line.get('customer'), vendor=line.get('vendor'),
        )
    return entry


@atomic
def reverse_entry(entry, *, date=None, memo=None, user=None, event=None):
    """Cancel `entry` with a new entry that has every debit and credit swapped.

    The reversal has the same source as the original. Its event defaults to
    "reversal:<entry number>". An entry can only be reversed once, and a
    reversal itself cannot be reversed (post the original again instead).
    """
    if entry.kind == JournalEntry.REVERSAL:
        raise ValidationError('A reversal entry cannot itself be reversed.')
    if entry.reversals.exists():
        raise ValidationError(f'{entry.number} has already been reversed.')
    lines = [
        {
            'account': line.account, 'debit': line.credit, 'credit': line.debit,
            'memo': line.memo, 'customer': line.customer, 'vendor': line.vendor,
        }
        for line in entry.lines.select_related('account', 'customer', 'vendor')
    ]
    return post_entry(
        date=date or timezone.localdate(),
        memo=memo or f'Reversal of {entry.number}: {entry.memo}',
        lines=lines,
        kind=JournalEntry.REVERSAL,
        event=event or f'reversal:{entry.number}',
        source=entry.source,
        user=user,
        reverses=entry,
    )


def account_balance(key_or_account, as_of=None):
    """Balance of an account (by key or Account) on its normal side. See Account.balance."""
    return _resolve_account(key_or_account).balance(as_of=as_of)


# ---------------------------------------------------------------------------
# Small helpers for the hooks
# ---------------------------------------------------------------------------

def stock_value(movements):
    """Standard-cost value of some stock movements: sum of |quantity| x unit_cost."""
    total = Decimal('0')
    for movement in movements:
        cost = movement.unit_cost
        if cost is None:
            # Movements from before the journal existed have no snapshot:
            # the item's current cost price is the best figure there is.
            cost = movement.item.cost_price
        total += abs(movement.quantity) * (cost or Decimal('0'))
    return money(total)


def _entries_for(source):
    return JournalEntry.objects.filter(
        content_type=ContentType.objects.get_for_model(source), object_id=source.pk,
    )


def _stock_move_entry(*, debit, credit, value, date, memo, event, source, user):
    """Two-line entry for a stock movement valued at `value`."""
    if value <= 0:
        return None
    return post_entry(
        date=date, memo=memo, event=event, source=source, user=user,
        lines=[{'account': debit, 'debit': value}, {'account': credit, 'credit': value}],
    )


# ---------------------------------------------------------------------------
# Sales: invoices, payments, returns, credit notes
# ---------------------------------------------------------------------------

def post_invoice_issued(invoice, sale_movements, user=None, date=None):
    """Dr AR (total) / Cr Sales (subtotal) / Cr Sales tax, and Dr COGS / Cr Inventory
    at the standard cost of the stock that left. One entry, event "invoice_issued"."""
    customer = invoice.customer
    lines = []
    total = invoice.total
    if total > 0:
        lines += [
            {'account': 'ar', 'debit': total, 'customer': customer, 'memo': 'Invoice total'},
            {'account': 'sales', 'credit': invoice.subtotal},
            {'account': 'sales_tax', 'credit': invoice.tax_amount},
        ]
    cost = stock_value(sale_movements)
    if cost > 0:
        lines += [
            {'account': 'cogs', 'debit': cost, 'memo': 'Cost of items sold'},
            {'account': 'inventory', 'credit': cost},
        ]
    if not lines:
        return None
    return post_entry(
        date=invoice.issue_date or date or timezone.localdate(),
        memo=f'Invoice {invoice.invoice_number} issued to {customer.name}',
        lines=lines, event='invoice_issued', source=invoice, user=user,
    )


def post_invoice_voided(invoice, user=None, date=None, restock_movements=None):
    """Reverse the invoice's issue entry (event "invoice_voided"). Payments are left alone.

    `restock_movements` are the stock movements the void put back on the shelf.
    If their value differs from the cost the issue entry took out (for example
    an old invoice that never moved stock when it was issued), the difference
    is posted too (event "void_stock_difference"), so Inventory keeps matching
    the stock on hand.
    """
    date = date or timezone.localdate()
    entry = _entries_for(invoice).filter(event='invoice_issued').first()
    reversal = None
    if entry is not None and not entry.reversals.exists():
        reversal = reverse_entry(
            entry, date=date, user=user, event='invoice_voided',
            memo=f'Invoice {invoice.invoice_number} voided',
        )
    if restock_movements is not None:
        taken_out = Decimal('0')
        if entry is not None:
            taken_out = entry.lines.filter(account__key='inventory').aggregate(
                total=Sum('credit'))['total'] or Decimal('0')
        difference = money(stock_value(restock_movements) - taken_out)
        if difference:
            up = difference > 0
            post_entry(
                date=date, memo=f'Stock difference on voiding {invoice.invoice_number}',
                event='void_stock_difference', source=invoice, user=user,
                lines=[
                    {'account': 'inventory' if up else 'inventory_adjustments', 'debit': abs(difference)},
                    {'account': 'inventory_adjustments' if up else 'inventory', 'credit': abs(difference)},
                ],
            )
    return reversal


def post_payment(payment, user=None):
    """Customer payment: Dr Cash or Bank / Cr AR."""
    invoice = payment.invoice
    amount = money(payment.amount)
    if amount <= 0:
        return None
    return post_entry(
        date=payment.payment_date,
        memo=f'Payment on {invoice.invoice_number} from {invoice.customer.name}',
        event='payment', source=payment, user=user,
        lines=[
            {'account': method_account(payment.method), 'debit': amount},
            {'account': 'ar', 'credit': amount, 'customer': invoice.customer},
        ],
    )


def post_credit_note(credit_note, user=None, date=None):
    """A credit note from a return: Dr Sales returns / Cr Customer credits."""
    amount = money(credit_note.amount)
    if amount <= 0:
        return None
    return post_entry(
        date=date or timezone.localdate(),
        memo=f'Credit note {credit_note.credit_number} for {credit_note.customer.name}',
        event='credit_note', source=credit_note, user=user,
        lines=[
            {'account': 'sales_returns', 'debit': amount},
            {'account': 'customer_credits', 'credit': amount, 'customer': credit_note.customer},
        ],
    )


def post_return_restock(record, movement, user=None):
    """Returned goods back on the shelf: Dr Inventory / Cr COGS at standard cost."""
    return _stock_move_entry(
        debit='inventory', credit='cogs', value=stock_value([movement]),
        date=record.date_returned, memo=f'Restock from return #{record.pk}',
        event='return_restock', source=record, user=user,
    )


def post_credit_applied(application, user=None, date=None):
    """Credit used against an invoice: Dr Customer credits / Cr AR."""
    amount = money(application.amount)
    if amount <= 0:
        return None
    customer = application.credit_note.customer
    return post_entry(
        date=date or timezone.localdate(),
        memo=f'{application.credit_note.credit_number} applied to {application.invoice.invoice_number}',
        event='credit_applied', source=application, user=user,
        lines=[
            {'account': 'customer_credits', 'debit': amount, 'customer': customer},
            {'account': 'ar', 'credit': amount, 'customer': customer},
        ],
    )


def post_credit_refunded(credit_note, amount, user=None):
    """Credit paid back to the customer: Dr Customer credits / Cr Cash or Bank."""
    amount = money(amount)
    if amount <= 0:
        return None
    return post_entry(
        date=credit_note.refund_date or timezone.localdate(),
        memo=f'Refund of {credit_note.credit_number} to {credit_note.customer.name}',
        event='credit_refunded', source=credit_note, user=user,
        lines=[
            {'account': 'customer_credits', 'debit': amount, 'customer': credit_note.customer},
            {'account': method_account(credit_note.refund_method), 'credit': amount},
        ],
    )


# ---------------------------------------------------------------------------
# Purchasing
# ---------------------------------------------------------------------------

def post_goods_received(receipt, user=None):
    """Delivery from a vendor: Dr Materials / Cr AP.

    The value is what was received (quantity x price paid). The order's tax and
    shipping are added once, on its first delivery.
    """
    po = receipt.purchase_order
    lines = [
        {'account': 'materials', 'debit': line.line_total, 'memo': f'{line.po_line.item_name} x{line.quantity}'}
        for line in receipt.lines.select_related('po_line')
    ]
    # "First" by order of entry, so a replay of old deliveries gets it right too.
    is_first_receipt = not po.receipts.filter(pk__lt=receipt.pk).exists()
    if is_first_receipt:
        lines.append({'account': 'materials', 'debit': po.tax_amount, 'memo': 'Purchase tax'})
        lines.append({'account': 'materials', 'debit': money(po.shipping_cost or 0), 'memo': 'Shipping / other charges'})
    total = money(sum((money(line['debit'] or 0) for line in lines), Decimal('0')))
    if total <= 0:
        return None
    lines.append({'account': 'ap', 'credit': total, 'vendor': po.vendor})
    return post_entry(
        date=receipt.received_date,
        memo=f'{receipt.receipt_number} for {po.po_number} from {po.vendor.name}',
        event='goods_received', source=receipt, user=user, lines=lines,
    )


def post_purchase_payment(payment, user=None):
    """Paying a vendor: Dr AP / Cr Cash or Bank."""
    po = payment.purchase_order
    amount = money(payment.amount)
    if amount <= 0:
        return None
    return post_entry(
        date=payment.payment_date,
        memo=f'Payment on {po.po_number} to {po.vendor.name}',
        event='purchase_payment', source=payment, user=user,
        lines=[
            {'account': 'ap', 'debit': amount, 'vendor': po.vendor},
            {'account': method_account(payment.method), 'credit': amount},
        ],
    )


# ---------------------------------------------------------------------------
# Expenses (freely editable, so an edit reverses the old entry and posts anew)
# ---------------------------------------------------------------------------

def _expense_lines(report):
    from .chart import expense_account_for
    lines = []
    total = Decimal('0')
    for line in report.lines.all():
        amount = money(line.amount or 0)
        if amount <= 0:
            continue
        lines.append({
            'account': expense_account_for(line.category), 'debit': amount,
            'memo': line.description or line.category,
        })
        total += amount
    if lines:
        lines.append({'account': PAID_FROM_ACCOUNTS[report.paid_from or 'cash'], 'credit': money(total)})
    return lines


def _same_lines(entry, new_lines, date):
    """True when `entry` already says exactly what `new_lines` would (memos ignored)."""
    old = sorted((line.account_id, line.debit, line.credit) for line in entry.lines.all())
    new = sorted((_resolve_account(line['account']).pk, money(line.get('debit') or 0),
                  money(line.get('credit') or 0)) for line in new_lines)
    return entry.date == date and old == new


def post_expense_report(report, user=None):
    """Post an expense report, or bring its entry up to date after an edit.

    Versions are numbered: the first is event "expense_report", later ones
    "expense_report_v2", "_v3", ... Before a new version is posted, the
    current one is reversed (event "expense_report_rev_<entry id>"), dated
    like the entry it cancels so earlier months end up showing exactly what the
    report says now. Edits that don't change any amount, account or the date
    post nothing.
    """
    versions = _entries_for(report).filter(kind=JournalEntry.AUTO, event__startswith='expense_report')
    current = next((entry for entry in versions.order_by('-id') if not entry.reversals.exists()), None)
    new_lines = _expense_lines(report)

    if current is not None:
        if new_lines and _same_lines(current, new_lines, report.report_date):
            return current
        reverse_entry(
            current, date=current.date, user=user, event=f'expense_report_rev_{current.pk}',
            memo=f'{report.report_number} edited: cancels {current.number}',
        )
    if not new_lines:
        return None

    version = versions.count() + 1
    return post_entry(
        date=report.report_date,
        memo=f'{report.report_number} {report.name}',
        event='expense_report' if version == 1 else f'expense_report_v{version}',
        source=report, user=user, lines=new_lines,
    )


# ---------------------------------------------------------------------------
# Stock: production, write-offs, adjustments, cost changes
# ---------------------------------------------------------------------------

def post_production(batch, movement, user=None):
    """Finished goods made: Dr Inventory / Cr Production cost absorbed."""
    return _stock_move_entry(
        debit='inventory', credit='production_absorbed', value=stock_value([movement]),
        date=batch.production_date, memo=f'Production batch {batch.batch_code}',
        event='production', source=batch, user=user,
    )


def post_damage(report, movement, user=None):
    """Damaged stock written off: Dr Stock losses / Cr Inventory."""
    return _stock_move_entry(
        debit='stock_losses', credit='inventory', value=stock_value([movement]),
        date=report.date_reported, memo=f'Damage report #{report.pk}: {report.item.name} x{report.quantity}',
        event='damage', source=report, user=user,
    )


def post_expiry(writeoff, movement, user=None):
    """Expired stock written off: Dr Stock losses / Cr Inventory."""
    return _stock_move_entry(
        debit='stock_losses', credit='inventory', value=stock_value([movement]),
        date=writeoff.date_noticed, memo=f'Expiry write-off #{writeoff.pk}: {writeoff.item.name} x{writeoff.quantity}',
        event='expiry', source=writeoff, user=user,
    )


def post_stock_adjustment(movement, user=None, date=None):
    """Manual count correction. Stock found: Dr Inventory / Cr Inventory adjustments.
    Stock missing: the other way round."""
    found = movement.quantity > 0
    return _stock_move_entry(
        debit='inventory' if found else 'inventory_adjustments',
        credit='inventory_adjustments' if found else 'inventory',
        value=stock_value([movement]), date=date or timezone.localdate(),
        memo=f'Stock adjustment {movement.item.name} {movement.quantity:+d}: {movement.note or ""}',
        event='stock_adjustment', source=movement, user=user,
    )


def post_revaluation(item, old_cost, new_cost, stock_on_hand, user=None):
    """The item's cost price changed: revalue the stock on hand to the new price.

    Value change = stock x (new - old). Up: Dr Inventory / Cr Inventory
    adjustments; down: the other way round. Event "revaluation:<n>", n counting
    this item's cost changes, so every change gets its own entry.
    """
    change = money(Decimal(stock_on_hand) * (money(new_cost) - money(old_cost)))
    if change == 0:
        return None
    up = change > 0
    n = _entries_for(item).filter(event__startswith='revaluation:').count() + 1
    return post_entry(
        date=timezone.localdate(),
        memo=f'Cost of {item.name} changed {old_cost} -> {new_cost} on {stock_on_hand} in stock',
        event=f'revaluation:{n}', source=item, user=user,
        lines=[
            {'account': 'inventory' if up else 'inventory_adjustments', 'debit': abs(change)},
            {'account': 'inventory_adjustments' if up else 'inventory', 'credit': abs(change)},
        ],
    )
