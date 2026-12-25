from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone

from core.forms import BootstrapForm, BootstrapFormMixin
from .models import Account, JournalEntry

# Ready-made manual entries. Each line is (account key, side); the owner only
# types the amounts. "Blank" starts with two empty lines.
ENTRY_TEMPLATES = {
    'investment': {
        'label': 'Owner puts money in', 'icon': 'fa-sack-dollar',
        'memo': 'Owner investment',
        'help': 'Money you put into the business from your own pocket.',
        'lines': [('cash', 'debit'), ('capital', 'credit')],
    },
    'drawing': {
        'label': 'Owner takes money out', 'icon': 'fa-hand-holding-dollar',
        'memo': 'Owner drawing',
        'help': 'Money you take out of the business for yourself.',
        'lines': [('drawings', 'debit'), ('cash', 'credit')],
    },
    'loan_in': {
        'label': 'Loan received', 'icon': 'fa-building-columns',
        'memo': 'Loan received',
        'help': 'Borrowed money paid into the business.',
        'lines': [('bank', 'debit'), ('loans', 'credit')],
    },
    'loan_out': {
        'label': 'Loan repayment', 'icon': 'fa-money-bill-transfer',
        'memo': 'Loan repayment',
        'help': 'Paying back part of a loan.',
        'lines': [('loans', 'debit'), ('bank', 'credit')],
    },
    'to_bank': {
        'label': 'Cash into bank', 'icon': 'fa-arrow-right-to-bracket',
        'memo': 'Cash deposited in the bank',
        'help': 'Moving cash on hand into the bank account.',
        'lines': [('bank', 'debit'), ('cash', 'credit')],
    },
    'to_cash': {
        'label': 'Bank to cash', 'icon': 'fa-arrow-right-from-bracket',
        'memo': 'Cash withdrawn from the bank',
        'help': 'Taking cash out of the bank account.',
        'lines': [('cash', 'debit'), ('bank', 'credit')],
    },
    'opening': {
        'label': 'Opening balances', 'icon': 'fa-flag-checkered',
        'memo': 'Opening balances',
        'help': 'What the business had before you started using the app. Fill in what applies; '
                'the difference goes to Opening balance equity.',
        'lines': [('cash', 'debit'), ('bank', 'debit'), ('opening_equity', 'credit')],
        'kind': JournalEntry.OPENING,
    },
    'blank': {
        'label': 'Blank entry', 'icon': 'fa-pen-to-square',
        'memo': '',
        'help': 'Any other entry. Debits must equal credits.',
        'lines': [(None, 'debit'), (None, 'credit')],
    },
}


def template_initial(name):
    """Initial data for the entry form and its lines, from one of ENTRY_TEMPLATES."""
    template = ENTRY_TEMPLATES.get(name) or ENTRY_TEMPLATES['blank']
    accounts = {a.key: a.pk for a in Account.objects.filter(key__isnull=False)}
    lines = [{'account': accounts.get(key), 'side': side} for key, side in template['lines']]
    entry = {'date': timezone.localdate(), 'memo': template['memo'],
             'kind': template.get('kind', JournalEntry.MANUAL)}
    return entry, lines


class JournalEntryForm(BootstrapForm):
    date = forms.DateField(widget=forms.DateInput(attrs={'type': 'date'}))
    memo = forms.CharField(label='What is this for?', max_length=255,
                           widget=forms.TextInput(attrs={'placeholder': 'e.g. Owner investment'}))
    kind = forms.CharField(widget=forms.HiddenInput, required=False)

    def clean_kind(self):
        kind = self.cleaned_data.get('kind')
        return JournalEntry.OPENING if kind == JournalEntry.OPENING else JournalEntry.MANUAL


class AccountChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, account):
        return f'{account.code} · {account.name}'


class JournalLineForm(BootstrapFormMixin, forms.Form):
    account = AccountChoiceField(queryset=Account.objects.none(), required=False, empty_label='Choose account')
    memo = forms.CharField(max_length=255, required=False)
    debit = forms.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False)
    credit = forms.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['account'].queryset = Account.objects.filter(is_active=True)
        self.fields['account'].widget.attrs['aria-label'] = 'Account'
        self.fields['memo'].widget.attrs.update({'aria-label': 'Line note', 'placeholder': 'Optional'})
        for side in ('debit', 'credit'):
            self.fields[side].widget.attrs.update({
                'aria-label': side.capitalize(), 'inputmode': 'decimal', 'placeholder': '0.00',
                'step': '0.01', 'class': self.fields[side].widget.attrs['class'] + ' text-end',
            })

    def clean(self):
        data = super().clean()
        debit, credit = data.get('debit') or Decimal('0'), data.get('credit') or Decimal('0')
        if debit and credit:
            raise ValidationError('Put the amount in Debit or Credit, not both.')
        if (debit or credit) and not data.get('account'):
            raise ValidationError('Choose an account for this amount.')
        return data

    @property
    def is_filled(self):
        data = getattr(self, 'cleaned_data', {}) or {}
        return bool(data.get('account') and (data.get('debit') or data.get('credit')))


JournalLineFormSet = forms.formset_factory(JournalLineForm, extra=0, min_num=0)


def lines_from_formset(formset):
    """The filled-in lines as dicts for posting.post_entry."""
    return [
        {'account': f.cleaned_data['account'], 'debit': f.cleaned_data.get('debit') or 0,
         'credit': f.cleaned_data.get('credit') or 0, 'memo': f.cleaned_data.get('memo') or ''}
        for f in formset.forms if f.is_filled
    ]


class ReverseEntryForm(BootstrapForm):
    date = forms.DateField(label='Reversal date', widget=forms.DateInput(attrs={'type': 'date'}))
    reason = forms.CharField(max_length=200, required=False,
                             help_text='Optional. Shown on the reversal entry.')


class AccountForm(BootstrapForm):
    """Add an account, or rename one. System accounts keep their type."""

    code = forms.CharField(max_length=20)
    name = forms.CharField(max_length=100)
    type = forms.ChoiceField(choices=Account.TYPE_CHOICES)
    description = forms.CharField(max_length=255, required=False)
    is_active = forms.BooleanField(label='In use', required=False, initial=True,
                                   help_text='Inactive accounts keep their history but cannot get new entries.')

    def __init__(self, *args, instance=None, **kwargs):
        self.instance = instance
        if instance is not None and 'initial' not in kwargs:
            kwargs['initial'] = {'code': instance.code, 'name': instance.name, 'type': instance.type,
                                 'description': instance.description, 'is_active': instance.is_active}
        super().__init__(*args, **kwargs)
        if instance is not None and (instance.is_system or instance.lines.exists()):
            self.fields['type'].disabled = True
            self.fields['type'].help_text = 'Fixed: this account is used by the app or already has entries.'
        if instance is not None and instance.is_system:
            self.fields['is_active'].disabled = True
            self.fields['is_active'].help_text = 'The app posts to this account, so it is always in use.'

    def clean_code(self):
        code = self.cleaned_data['code'].strip()
        taken = Account.objects.filter(code=code)
        if self.instance is not None:
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise ValidationError('Another account already uses this code.')
        return code

    def save(self):
        account = self.instance or Account()
        for field in ('code', 'name', 'type', 'description', 'is_active'):
            if field in self.cleaned_data and not self.fields[field].disabled:
                setattr(account, field, self.cleaned_data[field])
        account.save()
        return account


class JournalFilterForm(BootstrapForm):
    start_date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    end_date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    account = AccountChoiceField(queryset=Account.objects.all(), required=False, empty_label='All accounts')
    kind = forms.ChoiceField(choices=[('', 'All kinds')] + JournalEntry.KIND_CHOICES, required=False)
    q = forms.CharField(label='Search', required=False,
                        widget=forms.TextInput(attrs={'placeholder': 'Number or memo', 'type': 'search'}))
