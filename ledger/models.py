"""The general ledger ("Journal"): accounts, journal entries and their lines.

Every business event that moves money or stock (an invoice issued, a payment,
a delivery, an expense...) is written here as one double-entry journal entry:
a set of lines whose debits add up to exactly the same as its credits.

Entries and lines are append-only. A mistake is never edited away; it is
cancelled by a *reversal* entry (the same lines with debit and credit swapped)
and, if needed, a corrected entry is posted after it. Use ledger/posting.py to
write entries; do not create them by hand.
"""

from decimal import Decimal

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q, Sum

from businesses.db import atomic
from core.money import money
from core.numbering import next_sequential_code


class Account(models.Model):
    """One account in the chart of accounts, e.g. 1000 Cash or 4000 Sales.

    System accounts (is_system=True) are created by the seed in ledger/chart.py
    and found by their `key` (e.g. "cash", "ar"), so posting code never depends
    on an account's code or name, which the owner may change later.
    """

    ASSET = 'asset'
    LIABILITY = 'liability'
    EQUITY = 'equity'
    INCOME = 'income'
    EXPENSE = 'expense'
    TYPE_CHOICES = [
        (ASSET, 'Asset'),
        (LIABILITY, 'Liability'),
        (EQUITY, 'Equity'),
        (INCOME, 'Income'),
        (EXPENSE, 'Expense'),
    ]
    # Assets and expenses grow with debits; everything else grows with credits.
    DEBIT_NORMAL_TYPES = frozenset({ASSET, EXPENSE})

    code = models.CharField(max_length=20, unique=True)
    name = models.CharField(max_length=100)
    type = models.CharField(max_length=10, choices=TYPE_CHOICES)
    # Stable name used by the posting code: "cash", "ar", "expcat:rent", ...
    # It is not a slug because expense category keys contain spaces.
    key = models.CharField(max_length=120, unique=True, null=True, blank=True)
    is_system = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    description = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['code']

    @property
    def is_debit_normal(self):
        return self.type in self.DEBIT_NORMAL_TYPES

    def balance(self, as_of=None):
        """Balance on its normal side: positive means "has money in it".

        Cash with $50 in it is 50.00; Sales of $200 is 200.00. A contra account
        such as Sales returns simply shows a negative number here.
        `as_of` (a date) counts only entries dated on or before it.
        """
        lines = self.lines.all()
        if as_of is not None:
            lines = lines.filter(entry__date__lte=as_of)
        totals = lines.aggregate(debit=Sum('debit'), credit=Sum('credit'))
        debit = totals['debit'] or Decimal('0')
        credit = totals['credit'] or Decimal('0')
        return money(debit - credit if self.is_debit_normal else credit - debit)

    def delete(self, *args, **kwargs):
        if self.lines.exists():
            raise ValidationError('An account with journal lines cannot be deleted. Mark it inactive instead.')
        super().delete(*args, **kwargs)

    def __str__(self):
        return f'{self.code} {self.name}'


class _AppendOnlyQuerySet(models.QuerySet):
    """Blocks bulk update/delete so journal history can never be rewritten."""

    def update(self, **kwargs):
        raise ValidationError('Journal records are append-only and cannot be updated.')

    def delete(self):
        raise ValidationError('Journal records are append-only and cannot be deleted.')


class JournalEntry(models.Model):
    """One balanced transaction: a date, a memo and two or more lines.

    `event` + `source` say what caused it, e.g. event "invoice_issued" with the
    Invoice as source. The pair is unique (for non-blank events), so posting the
    same business event twice just returns the entry already there. That makes
    the posting code safe to re-run.
    """

    AUTO = 'auto'
    MANUAL = 'manual'
    REVERSAL = 'reversal'
    OPENING = 'opening'
    KIND_CHOICES = [
        (AUTO, 'Automatic'),
        (MANUAL, 'Manual'),
        (REVERSAL, 'Reversal'),
        (OPENING, 'Opening balance'),
    ]

    number = models.CharField(max_length=20, unique=True, blank=True)
    date = models.DateField(help_text='The business date of the transaction, not when it was typed in.')
    memo = models.CharField(max_length=255, blank=True)
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default=AUTO)
    # Short code of the business event, e.g. "invoice_issued". Blank for manual entries.
    event = models.CharField(max_length=60, blank=True)
    # The document that caused the entry (invoice, payment, expense report...).
    content_type = models.ForeignKey(ContentType, on_delete=models.PROTECT, null=True, blank=True)
    object_id = models.PositiveIntegerField(null=True, blank=True)
    source = GenericForeignKey('content_type', 'object_id')
    # Set on a reversal entry: the entry it cancels.
    reverses = models.ForeignKey(
        'self', on_delete=models.PROTECT, null=True, blank=True, related_name='reversals',
    )
    # Empty only for entries written by a system replay with no user behind it.
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name='journal_entries',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    objects = _AppendOnlyQuerySet.as_manager()

    class Meta:
        ordering = ['date', 'id']
        verbose_name_plural = 'journal entries'
        constraints = [
            models.UniqueConstraint(
                fields=['content_type', 'object_id', 'event'],
                condition=~Q(event=''),
                name='ledger_one_entry_per_source_event',
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError('Journal entries are append-only. Reverse the entry instead.')
        with atomic():
            if not self.number:
                self.number = next_sequential_code(JournalEntry.objects, 'number', 'JE-')
            self.full_clean()
            super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Journal entries are append-only. Reverse the entry instead.')

    @property
    def total(self):
        """The entry's size: its total debits (which equal its total credits)."""
        return money(self.lines.aggregate(total=Sum('debit'))['total'] or 0)

    @property
    def is_reversed(self):
        return self.reversals.exists()

    def __str__(self):
        return f'{self.number} {self.date} {self.memo}'


class JournalLine(models.Model):
    """One side of an entry: an amount debited or credited to one account.

    Exactly one of debit / credit is above zero. The customer or vendor is
    filled in on receivable, payable and customer-credit lines so balances can
    be broken down per party later.
    """

    entry = models.ForeignKey(JournalEntry, on_delete=models.PROTECT, related_name='lines')
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name='lines')
    debit = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    credit = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    memo = models.CharField(max_length=255, blank=True)
    customer = models.ForeignKey(
        'customers.Customer', on_delete=models.PROTECT, null=True, blank=True, related_name='journal_lines',
    )
    vendor = models.ForeignKey(
        'vendors.Vendor', on_delete=models.PROTECT, null=True, blank=True, related_name='journal_lines',
    )

    objects = _AppendOnlyQuerySet.as_manager()

    class Meta:
        ordering = ['id']
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(debit__gte=0) & Q(credit__gte=0)
                    & ((Q(debit__gt=0) & Q(credit=0)) | (Q(debit=0) & Q(credit__gt=0)))
                ),
                name='ledger_line_exactly_one_side',
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError('Journal lines are append-only. Reverse the entry instead.')
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Journal lines are append-only. Reverse the entry instead.')

    def __str__(self):
        side = f'Dr {self.debit}' if self.debit else f'Cr {self.credit}'
        return f'{self.entry.number} | {self.account} | {side}'
