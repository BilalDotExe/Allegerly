"""The Journal pages. Every page is for the owner (superuser) only."""

from datetime import date

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from core.pagination import paginate
from core.permissions import superuser_required
from reports.forms import DateRangeForm
from reports.utils import export_csv
from . import posting, reports
from .chart import SYSTEM_DESCRIPTIONS
from .forms import (
    ENTRY_TEMPLATES, AccountForm, JournalEntryForm, JournalFilterForm, JournalLineFormSet,
    ReverseEntryForm, lines_from_formset, template_initial,
)
from .models import Account, JournalEntry
from .replay import check_journal

# Automatic entries are most of the journal, so they stay neutral.
KIND_TONES = {'auto': 'draft', 'manual': 'return', 'reversal': 'voided', 'opening': 'paid'}


def _with_sources(entries):
    """Attach `link` (the source document) and `tone` (pill colour) to each entry."""
    for entry in entries:
        entry.link = reports.source_link(entry)
        entry.tone = KIND_TONES.get(entry.kind, 'draft')
    return entries


def _csv_query(request):
    params = request.GET.copy()
    params['export'] = 'csv'
    params.pop('page', None)
    return params.urlencode()


# ---------------------------------------------------------------------------
# Journal list and entries
# ---------------------------------------------------------------------------

@superuser_required
def journal(request):
    entries = (JournalEntry.objects.select_related('content_type', 'created_by', 'reverses')
               .prefetch_related('lines__account', 'source').annotate(amount=Sum('lines__debit'))
               .order_by('-date', '-id'))
    form = JournalFilterForm(request.GET or None)
    if form.is_valid():
        data = form.cleaned_data
        if data.get('start_date'):
            entries = entries.filter(date__gte=data['start_date'])
        if data.get('end_date'):
            entries = entries.filter(date__lte=data['end_date'])
        if data.get('account'):
            entries = entries.filter(pk__in=data['account'].lines.values('entry'))
        if data.get('kind'):
            entries = entries.filter(kind=data['kind'])
        if data.get('q'):
            entries = entries.filter(Q(number__icontains=data['q']) | Q(memo__icontains=data['q']))

    if request.GET.get('export') == 'csv':
        rows = []
        for entry in entries:
            for line in entry.lines.all():
                rows.append([entry.number, entry.date, entry.get_kind_display(), entry.memo,
                             line.account.code, line.account.name, line.debit or '', line.credit or '', line.memo])
        return export_csv('journal.csv', ['Entry', 'Date', 'Kind', 'Memo', 'Account code', 'Account',
                                          'Debit', 'Credit', 'Line note'], rows)

    page_obj, pagination_query = paginate(request, entries)
    _with_sources(page_obj.object_list)
    checks = check_journal()
    return render(request, 'ledger/journal.html', {
        'page_obj': page_obj, 'pagination_query': pagination_query, 'form': form,
        'export_query': _csv_query(request), 'failed_checks': [c for c in checks if not c['ok']],
        'has_entries': JournalEntry.objects.exists(),
    })


@superuser_required
def entry_detail(request, pk):
    entry = get_object_or_404(
        JournalEntry.objects.select_related('created_by', 'reverses', 'content_type'), pk=pk)
    lines = list(entry.lines.select_related('account', 'customer', 'vendor'))
    _with_sources([entry])
    reversals = list(entry.reversals.all())
    return render(request, 'ledger/entry_detail.html', {
        'entry': entry, 'lines': lines, 'reversals': reversals,
        'total_debit': sum((line.debit for line in lines), 0),
        'total_credit': sum((line.credit for line in lines), 0),
        'can_reverse': entry.kind in (JournalEntry.MANUAL, JournalEntry.OPENING) and not reversals,
    })


@superuser_required
def entry_create(request):
    template_name = request.GET.get('template', 'blank')
    if template_name not in ENTRY_TEMPLATES:
        template_name = 'blank'
    entry_initial, line_initial = template_initial(template_name)
    form = JournalEntryForm(request.POST or None, initial=entry_initial)
    formset = JournalLineFormSet(request.POST or None, initial=line_initial, prefix='lines')

    if request.method == 'POST' and form.is_valid() and formset.is_valid():
        try:
            entry = posting.post_entry(
                date=form.cleaned_data['date'], memo=form.cleaned_data['memo'],
                kind=form.cleaned_data['kind'], lines=lines_from_formset(formset), user=request.user,
            )
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
        else:
            from audit.services import log as audit_log
            audit_log(request.user, 'journal_entry_created', entry, request=request)
            messages.success(request, f'Journal entry {entry.number} saved.')
            return redirect('ledger:entry_detail', pk=entry.pk)

    return render(request, 'ledger/entry_form.html', {
        'form': form, 'formset': formset, 'templates': ENTRY_TEMPLATES,
        'template_name': template_name, 'template': ENTRY_TEMPLATES[template_name],
    })


@superuser_required
def entry_reverse(request, pk):
    entry = get_object_or_404(JournalEntry, pk=pk)
    if entry.kind not in (JournalEntry.MANUAL, JournalEntry.OPENING):
        messages.error(request, 'Automatic entries are fixed by changing their document '
                                '(void the invoice, edit the expense...), not here.')
        return redirect('ledger:entry_detail', pk=pk)
    form = ReverseEntryForm(request.POST or None, initial={'date': timezone.localdate()})
    if request.method == 'POST' and form.is_valid():
        reason = form.cleaned_data.get('reason')
        memo = f'Reversal of {entry.number}: {reason or entry.memo}'
        try:
            reversal = posting.reverse_entry(entry, date=form.cleaned_data['date'], memo=memo, user=request.user)
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
        else:
            from audit.services import log as audit_log
            audit_log(request.user, 'journal_entry_reversed', entry,
                      changes={'reversal': reversal.number, 'reason': reason}, request=request)
            messages.success(request, f'{entry.number} reversed by {reversal.number}.')
            return redirect('ledger:entry_detail', pk=reversal.pk)
    return render(request, 'ledger/entry_reverse.html', {'entry': entry, 'form': form})


# ---------------------------------------------------------------------------
# Chart of accounts and account ledgers
# ---------------------------------------------------------------------------

# (heading, short subtitle) for each group on the Accounts page.
ACCOUNT_GROUPS = {
    Account.ASSET: ('Assets', 'What the business owns or is owed'),
    Account.LIABILITY: ('Liabilities', 'What the business owes'),
    Account.EQUITY: ('Equity', "The owner's stake"),
    Account.INCOME: ('Income', 'Money earned (all time)'),
    Account.EXPENSE: ('Expenses', 'Money spent (all time)'),
}


@superuser_required
def account_list(request):
    today = timezone.localdate()
    amounts = reports.balances()
    groups = []
    for type_value, _label in Account.TYPE_CHOICES:
        accounts = list(Account.objects.filter(type=type_value))
        for account in accounts:
            account.current_balance = amounts.get(account.pk, 0)
            account.about = account.description or SYSTEM_DESCRIPTIONS.get(account.key, '')
        heading, subtitle = ACCOUNT_GROUPS[type_value]
        groups.append({'label': heading, 'subtitle': subtitle, 'type': type_value, 'accounts': accounts,
                       'total': sum((a.current_balance for a in accounts), 0)})
    return render(request, 'ledger/account_list.html', {
        'groups': groups, 'sheet': reports.balance_sheet(today),
        'net_profit': reports.profit_between(None, today),
    })


@superuser_required
def account_create(request):
    form = AccountForm(request.POST or None, initial={'type': request.GET.get('type', Account.EXPENSE)})
    if request.method == 'POST' and form.is_valid():
        account = form.save()
        messages.success(request, f'Account {account} added.')
        return redirect('ledger:accounts')
    return render(request, 'ledger/account_form.html', {'form': form, 'title': 'New account'})


@superuser_required
def account_edit(request, pk):
    account = get_object_or_404(Account, pk=pk)
    form = AccountForm(request.POST or None, instance=account)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, f'Account {account} saved.')
        return redirect('ledger:account_ledger', pk=pk)
    return render(request, 'ledger/account_form.html', {'form': form, 'title': f'Edit {account}', 'account': account})


@superuser_required
def account_ledger(request, pk):
    account = get_object_or_404(Account, pk=pk)
    form = DateRangeForm(request.GET or None)
    start = end = None
    if form.is_valid():
        start, end = form.cleaned_data.get('start_date'), form.cleaned_data.get('end_date')
    opening, lines = reports.account_lines(account, start, end)
    total_debit, total_credit = reports.line_totals(lines)

    if request.GET.get('export') == 'csv':
        return export_csv(f'account_{account.code}.csv',
                          ['Date', 'Entry', 'Memo', 'Party', 'Debit', 'Credit', 'Balance'],
                          [[l.entry.date, l.entry.number, l.memo or l.entry.memo,
                            l.customer or l.vendor or '', l.debit or '', l.credit or '', l.balance]
                           for l in reversed(lines)])

    page_obj, pagination_query = paginate(request, lines)
    return render(request, 'ledger/account_ledger.html', {
        'account': account, 'form': form, 'opening': opening, 'start': start,
        'closing': account.balance(as_of=end), 'page_obj': page_obj,
        'total_debit': total_debit, 'total_credit': total_credit,
        'pagination_query': pagination_query, 'export_query': _csv_query(request),
    })


# ---------------------------------------------------------------------------
# Statements
# ---------------------------------------------------------------------------

def _period(request, default_start):
    """start, end and the filter form from ?start_date=&end_date= (default: default_start..today)."""
    today = timezone.localdate()
    form = DateRangeForm(request.GET or None)
    start, end = default_start, today
    if form.is_valid():
        start = form.cleaned_data.get('start_date') or start
        end = form.cleaned_data.get('end_date') or end
    if start > end:
        start, end = end, start
    if not form.is_bound:
        # Show the dates the report is using instead of empty boxes.
        form = DateRangeForm(initial={'start_date': start, 'end_date': end})
    return form, start, end


def _statement_context(request, start, end, single_date=False):
    """Quick-date buttons and the CSV link for a statement page."""
    today = timezone.localdate()
    if single_date:
        this_month, last_month, this_year, last_year = reports.period_presets(today)
        choices = [('Today', today), ('End of last month', last_month[2]), ('End of last year', last_year[2])]
        presets = [{'label': label, 'query': f'end_date={day:%Y-%m-%d}', 'current': end == day}
                   for label, day in choices]
    else:
        presets = [{'label': label, 'query': f'start_date={p_start:%Y-%m-%d}&end_date={p_end:%Y-%m-%d}',
                    'current': start == p_start and end == p_end}
                   for label, p_start, p_end in reports.period_presets(today)]
    return {'presets': presets, 'export_query': _csv_query(request)}


def _money_rows_csv(filename, sections):
    rows = []
    for title, items, total in sections:
        rows.append([title, ''])
        rows += [[f'  {r["account"].code} {r["account"].name}', r['amount']] for r in items]
        rows.append([f'Total {title.lower()}', total])
    return export_csv(filename, ['Line', 'Amount'], rows)


@superuser_required
def profit_loss(request):
    form, start, end = _period(request, date(timezone.localdate().year, 1, 1))
    report = reports.profit_and_loss(start, end)
    if request.GET.get('export') == 'csv':
        rows = []
        for title, section in (('Income', report['income']), ('Cost of sales', report['cost']),
                               ('Expenses', report['expenses'])):
            rows.append([title, '', ''])
            rows += [[f'  {r["account"].code} {r["account"].name}', r['amount'], r['previous']] for r in section['rows']]
            rows.append([f'Total {title.lower()}', section['total'], section['previous']])
        rows.append(['Gross profit', report['gross']['amount'], report['gross']['previous']])
        rows.append(['Net profit', report['net']['amount'], report['net']['previous']])
        return export_csv('profit_and_loss.csv', ['Line', f'{start} to {end}',
                                                  f'{report["prev_start"]} to {report["prev_end"]}'], rows)
    return render(request, 'ledger/profit_loss.html', {
        'form': form, 'report': report, **_statement_context(request, start, end)})


@superuser_required
def balance_sheet(request):
    form, _start, as_of = _period(request, timezone.localdate())
    report = reports.balance_sheet(as_of)
    if request.GET.get('export') == 'csv':
        return _money_rows_csv('balance_sheet.csv', [
            ('Assets', report['assets'], report['total_assets']),
            ('Liabilities', report['liabilities'], report['total_liabilities']),
            ('Equity', report['equity'] + [{'account': type('P', (), {'code': '', 'name': 'Profit to date'}),
                                            'amount': report['profit']}], report['total_equity']),
        ])
    return render(request, 'ledger/balance_sheet.html', {
        'form': form, 'report': report, **_statement_context(request, as_of, as_of, single_date=True)})


@superuser_required
def trial_balance(request):
    form, _start, as_of = _period(request, timezone.localdate())
    report = reports.trial_balance(as_of)
    if request.GET.get('export') == 'csv':
        return export_csv('trial_balance.csv', ['Code', 'Account', 'Debit', 'Credit'],
                          [[r['account'].code, r['account'].name, r['debit'] or '', r['credit'] or '']
                           for r in report['rows']] + [['', 'Total', report['total_debit'], report['total_credit']]])
    return render(request, 'ledger/trial_balance.html', {
        'form': form, 'report': report, 'checks': check_journal(),
        **_statement_context(request, as_of, as_of, single_date=True)})


@superuser_required
def cash_summary(request):
    form, start, end = _period(request, reports.month_start(timezone.localdate()))
    report = reports.cash_summary(start, end)
    if request.GET.get('export') == 'csv':
        rows = [['Opening balance', report['opening']]]
        rows += [[f'In: {r["label"]}', r['amount']] for r in report['rows_in']]
        rows += [[f'Out: {r["label"]}', -r['amount']] for r in report['rows_out']]
        rows.append(['Closing balance', report['closing']])
        return export_csv('cash_summary.csv', ['Line', 'Amount'], rows)
    return render(request, 'ledger/cash_summary.html', {
        'form': form, 'report': report, **_statement_context(request, start, end)})
