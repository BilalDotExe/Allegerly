"""Read-only views of the journal: statements, account ledgers and source links.

Balances are worked out from the journal lines every time (no stored totals),
so a statement is always exactly what the entries say.
"""

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q, Sum
from django.urls import NoReverseMatch, reverse

from core.money import money
from .models import Account, JournalEntry, JournalLine

ZERO = Decimal('0.00')


# ---------------------------------------------------------------------------
# Account balances
# ---------------------------------------------------------------------------

def _signed(account, debit, credit):
    """Debit/credit totals as a balance on the account's normal side."""
    debit, credit = debit or ZERO, credit or ZERO
    return money(debit - credit if account.is_debit_normal else credit - debit)


def balances(start=None, end=None):
    """{account id: balance} for lines dated between start and end (either may be None)."""
    lines = JournalLine.objects.all()
    if start:
        lines = lines.filter(entry__date__gte=start)
    if end:
        lines = lines.filter(entry__date__lte=end)
    totals = {row['account']: row for row in
              lines.values('account').annotate(debit=Sum('debit'), credit=Sum('credit'))}
    result = {}
    for account in Account.objects.all():
        row = totals.get(account.pk)
        result[account.pk] = _signed(account, row and row['debit'], row and row['credit'])
    return result


def balance_of(key, end=None):
    account = Account.objects.filter(key=key).first()
    return account.balance(as_of=end) if account else ZERO


def _rows(accounts, amounts):
    rows = [{'account': a, 'amount': amounts.get(a.pk, ZERO)} for a in accounts]
    # Keep accounts that have something in them, or are still in use.
    return [r for r in rows if r['amount'] or r['account'].is_active and r['account'].is_system]


def _total(rows, field='amount'):
    return money(sum((r[field] for r in rows), ZERO))


# ---------------------------------------------------------------------------
# Periods
# ---------------------------------------------------------------------------

def month_start(day):
    return day.replace(day=1)


def _shift_months(day, months, to_month_end=False):
    """`day` moved back `months` months; the day is clamped to the month's length."""
    import calendar
    index = day.year * 12 + day.month - 1 - months
    year, month = divmod(index, 12)
    last = calendar.monthrange(year, month + 1)[1]
    return date(year, month + 1, last if to_month_end else min(day.day, last))


def previous_period(start, end):
    """The period to compare start..end with.

    Periods that start on the 1st compare with the same dates whole months
    earlier: Dec 1-20 with Nov 1-20, Jan 1-Dec 20 with the same dates last
    year. Anything else compares with the same number of days just before it.
    """
    if start.day == 1:
        months = (end.year - start.year) * 12 + end.month - start.month + 1
        is_month_end = (end + timedelta(days=1)).day == 1
        return _shift_months(start, months), _shift_months(end, months, to_month_end=is_month_end)
    length = (end - start).days + 1
    prev_end = start - timedelta(days=1)
    return prev_end - timedelta(days=length - 1), prev_end


def period_presets(today):
    """(label, start, end) shortcuts for the statement filters."""
    this_month = month_start(today)
    last_month_end = this_month - timedelta(days=1)
    return [
        ('This month', this_month, today),
        ('Last month', month_start(last_month_end), last_month_end),
        ('This year', date(today.year, 1, 1), today),
        ('Last year', date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)),
    ]


# ---------------------------------------------------------------------------
# Statements
# ---------------------------------------------------------------------------

def _is_cost_of_sales(account):
    return account.type == Account.EXPENSE and account.code.startswith('5')


def profit_and_loss(start, end):
    """Income, cost of sales and expenses for start..end, with the previous period beside it."""
    prev_start, prev_end = previous_period(start, end)
    now, before = balances(start, end), balances(prev_start, prev_end)
    accounts = list(Account.objects.all())

    def section(predicate):
        rows = []
        for account in accounts:
            if not predicate(account):
                continue
            amount, previous = now.get(account.pk, ZERO), before.get(account.pk, ZERO)
            if amount or previous:
                rows.append({'account': account, 'amount': amount, 'previous': previous})
        return {'rows': rows, 'total': _total(rows), 'previous': _total(rows, 'previous')}

    income = section(lambda a: a.type == Account.INCOME)
    cost = section(_is_cost_of_sales)
    expenses = section(lambda a: a.type == Account.EXPENSE and not _is_cost_of_sales(a))

    def diff(a, b):
        return {'amount': money(a['total'] - b['total']), 'previous': money(a['previous'] - b['previous'])}

    gross = diff(income, cost)
    net = {'amount': money(gross['amount'] - expenses['total']),
           'previous': money(gross['previous'] - expenses['previous'])}
    return {'start': start, 'end': end, 'prev_start': prev_start, 'prev_end': prev_end,
            'income': income, 'cost': cost, 'expenses': expenses, 'gross': gross, 'net': net}


def profit_between(start, end):
    """Net profit for a period: income minus all expenses."""
    amounts = balances(start, end)
    income = expense = ZERO
    for account in Account.objects.all():
        if account.type == Account.INCOME:
            income += amounts[account.pk]
        elif account.type == Account.EXPENSE:
            expense += amounts[account.pk]
    return money(income - expense)


def balance_sheet(as_of):
    """Assets = liabilities + equity on a date. Profit not yet moved into equity
    (the app never closes the books) is shown as its own equity line."""
    amounts = balances(end=as_of)
    accounts = list(Account.objects.all())
    assets = _rows([a for a in accounts if a.type == Account.ASSET], amounts)
    liabilities = _rows([a for a in accounts if a.type == Account.LIABILITY], amounts)
    equity = _rows([a for a in accounts if a.type == Account.EQUITY], amounts)
    profit = profit_between(None, as_of)
    total_assets = _total(assets)
    total_liabilities = _total(liabilities)
    total_equity = money(_total(equity) + profit)
    return {
        'as_of': as_of, 'assets': assets, 'liabilities': liabilities, 'equity': equity,
        'profit': profit, 'total_assets': total_assets, 'total_liabilities': total_liabilities,
        'total_equity': total_equity,
        'total_liabilities_equity': money(total_liabilities + total_equity),
        'balances': total_assets == money(total_liabilities + total_equity),
    }


def trial_balance(as_of):
    """Every account with a balance, put in the debit or credit column."""
    lines = JournalLine.objects.filter(entry__date__lte=as_of)
    totals = {row['account']: row for row in
              lines.values('account').annotate(debit=Sum('debit'), credit=Sum('credit'))}
    rows = []
    for account in Account.objects.all():
        row = totals.get(account.pk)
        if not row:
            continue
        net = money((row['debit'] or ZERO) - (row['credit'] or ZERO))
        if net == 0:
            continue
        rows.append({'account': account, 'debit': net if net > 0 else ZERO, 'credit': -net if net < 0 else ZERO})
    total_debit, total_credit = _total(rows, 'debit'), _total(rows, 'credit')
    return {'as_of': as_of, 'rows': rows, 'total_debit': total_debit, 'total_credit': total_credit,
            'balances': total_debit == total_credit}


# Which kind of money movement each event is, for the cash summary.
CASH_GROUPS = [
    ('Customer payments', lambda e: e.event == 'payment'),
    ('Refunds to customers', lambda e: e.event == 'credit_refunded'),
    ('Vendor payments', lambda e: e.event == 'purchase_payment'),
    ('Expenses', lambda e: e.event.startswith('expense_report')),
    ('Owner, loans & transfers', lambda e: e.kind in (JournalEntry.MANUAL, JournalEntry.OPENING)),
]


def _cash_group(entry):
    for label, test in CASH_GROUPS:
        if test(entry):
            return label
    return 'Other'


def cash_summary(start, end):
    """Money into and out of Cash and Bank for start..end, grouped by what caused it."""
    accounts = list(Account.objects.filter(key__in=['cash', 'bank']))
    opening = {a.pk: a.balance(as_of=start - timedelta(days=1)) for a in accounts}
    lines = (JournalLine.objects.filter(account__in=accounts, entry__date__gte=start, entry__date__lte=end)
             .select_related('entry'))
    money_in, money_out = {}, {}
    for line in lines:
        group = _cash_group(line.entry)
        if line.debit:
            money_in[group] = money_in.get(group, ZERO) + line.debit
        else:
            money_out[group] = money_out.get(group, ZERO) + line.credit
    order = [label for label, _test in CASH_GROUPS] + ['Other']
    rows_in = [{'label': g, 'amount': money(money_in[g])} for g in order if g in money_in]
    rows_out = [{'label': g, 'amount': money(money_out[g])} for g in order if g in money_out]
    total_in, total_out = _total(rows_in), _total(rows_out)
    total_opening = money(sum(opening.values(), ZERO))
    return {
        'start': start, 'end': end,
        'accounts': [{'account': a, 'opening': opening[a.pk], 'closing': a.balance(as_of=end)} for a in accounts],
        'rows_in': rows_in, 'rows_out': rows_out, 'total_in': total_in, 'total_out': total_out,
        'opening': total_opening, 'closing': money(total_opening + total_in - total_out),
    }


# ---------------------------------------------------------------------------
# Account ledger
# ---------------------------------------------------------------------------

def account_lines(account, start=None, end=None):
    """(opening balance, lines newest first each with a running `balance`) for one account."""
    opening = account.balance(as_of=start - timedelta(days=1)) if start else ZERO
    lines = account.lines.select_related('entry', 'customer', 'vendor').order_by('entry__date', 'entry_id', 'id')
    if start:
        lines = lines.filter(entry__date__gte=start)
    if end:
        lines = lines.filter(entry__date__lte=end)
    running = opening
    result = []
    for line in lines:
        running = money(running + _signed(account, line.debit, line.credit))
        line.balance = running
        result.append(line)
    result.reverse()
    return opening, result


def line_totals(lines):
    """(total debits, total credits) for a list of journal lines."""
    debit = sum((line.debit for line in lines), ZERO)
    credit = sum((line.credit for line in lines), ZERO)
    return money(debit), money(credit)


# ---------------------------------------------------------------------------
# Links back to the documents that caused an entry
# ---------------------------------------------------------------------------

def _source_link(source):
    """(label, url) for an entry's source document, or (label, None) when it has no page."""
    name = source.__class__.__name__
    try:
        if name == 'Invoice':
            return source.invoice_number, reverse('invoices:detail', args=[source.pk])
        if name == 'Payment':
            return f'Payment on {source.invoice.invoice_number}', reverse('invoices:detail', args=[source.invoice_id])
        if name == 'CreditNote':
            return source.credit_number, reverse('invoices:credit_detail', args=[source.pk])
        if name == 'CreditApplication':
            return source.credit_note.credit_number, reverse('invoices:credit_detail', args=[source.credit_note_id])
        if name == 'ReturnRecord':
            return f'Return #{source.pk}', reverse('returns:list')
        if name == 'GoodsReceipt':
            return source.receipt_number, reverse('purchasing:detail', args=[source.purchase_order_id])
        if name == 'PurchasePayment':
            return f'Payment on {source.purchase_order.po_number}', reverse('purchasing:detail', args=[source.purchase_order_id])
        if name == 'ExpenseReport':
            return source.report_number, reverse('expenses:detail', args=[source.pk])
        if name == 'ProductionBatch':
            return source.batch_code, reverse('production:list')
        if name == 'DamageReport':
            return f'Damage #{source.pk}', reverse('damages:list')
        if name == 'ExpiryWriteOff':
            return f'Expiry #{source.pk}', reverse('inventory:expiry_list')
        if name == 'StockMovement':
            return f'Stock adjustment #{source.pk}', reverse('inventory:movements')
        if name == 'Item':
            return source.name, reverse('inventory:detail', args=[source.pk])
    except NoReverseMatch:
        pass
    return str(source), None


def source_link(entry):
    """{'label', 'url'} for the document behind an entry, or None for manual entries."""
    if not entry.content_type_id:
        return None
    source = entry.source
    if source is None:
        return {'label': 'Deleted record', 'url': None}
    label, url = _source_link(source)
    return {'label': label, 'url': url}


def entries_for_document(document):
    """Journal entries caused by a document and by the records hanging off it
    (an invoice's payments and credits, a PO's deliveries and payments...)."""
    sources = [document]
    name = document.__class__.__name__
    if name == 'Invoice':
        sources += list(document.payments.all()) + list(document.credit_applications.all())
    elif name == 'PurchaseOrder':
        sources += list(document.receipts.all()) + list(document.payments.all())
    elif name == 'CreditNote':
        sources += list(document.applications.all())
        if document.return_record_id:
            sources.append(document.return_record)
    query = Q(pk__in=[])
    for source in sources:
        query |= Q(content_type=ContentType.objects.get_for_model(source), object_id=source.pk)
    return JournalEntry.objects.filter(query).prefetch_related('lines__account').order_by('date', 'id')


# ---------------------------------------------------------------------------
# Owner Home
# ---------------------------------------------------------------------------

SNAPSHOT = [
    ('cash', 'Cash', 'In hand'),
    ('bank', 'Bank', 'In the account'),
    ('ar', 'Owed to you', 'Customers'),
    ('ap', 'You owe', 'Vendors & unpaid expenses'),
    ('inventory', 'Stock value', 'At cost'),
]


def money_snapshot():
    """Today's balances for the Home tiles, each linking to its account ledger."""
    accounts = {a.key: a for a in Account.objects.filter(key__in=[key for key, _l, _f in SNAPSHOT])}
    amounts = balances()
    tiles = []
    for key, label, foot in SNAPSHOT:
        account = accounts.get(key)
        if account is not None:
            tiles.append({'label': label, 'foot': foot, 'value': amounts.get(account.pk, ZERO),
                          'href': reverse('ledger:account_ledger', args=[account.pk])})
    return tiles


def opening_balances_row(tiles):
    """A Home "Needs attention" row asking for opening balances, while Cash or
    Bank is below zero and none have been entered (the journal only knows
    about money since the app was first used)."""
    below_zero = [t['label'] for t in tiles if t['label'] in ('Cash', 'Bank') and t['value'] < 0]
    if not below_zero or JournalEntry.objects.filter(kind=JournalEntry.OPENING).exists():
        return None
    return {'icon': 'fa-flag-checkered', 'tone': 'warn',
            'label': f"{' and '.join(below_zero)} below zero in the journal",
            'detail': 'Enter what you had before using the app',
            'href': reverse('ledger:entry_create') + '?template=opening', 'action': 'Opening balances'}
