"""The chart of accounts every business starts with, plus expense-category accounts."""

# (key, code, name, type). The key is what the posting code looks accounts up by.
SYSTEM_ACCOUNTS = [
    ('cash', '1000', 'Cash', 'asset'),
    ('bank', '1010', 'Bank', 'asset'),
    ('ar', '1100', 'Accounts receivable', 'asset'),
    ('inventory', '1200', 'Inventory', 'asset'),
    ('ap', '2000', 'Accounts payable', 'liability'),
    ('sales_tax', '2100', 'Sales tax payable', 'liability'),
    ('customer_credits', '2200', 'Customer credits', 'liability'),
    ('loans', '2300', 'Loans', 'liability'),
    ('capital', '3000', "Owner's capital", 'equity'),
    ('drawings', '3100', "Owner's drawings", 'equity'),
    ('opening_equity', '3900', 'Opening balance equity', 'equity'),
    ('sales', '4000', 'Sales', 'income'),
    # A contra-income account: it normally carries a debit balance. Reports
    # will subtract it from Sales; the ledger just stores the lines.
    ('sales_returns', '4100', 'Sales returns', 'income'),
    ('cogs', '5000', 'Cost of goods sold', 'expense'),
    ('materials', '5100', 'Materials & supplies', 'expense'),
    ('production_absorbed', '5150', 'Production cost absorbed', 'expense'),
    ('stock_losses', '5200', 'Stock losses', 'expense'),
    ('inventory_adjustments', '5300', 'Inventory adjustments', 'expense'),
    ('other_expenses', '6900', 'Other expenses', 'expense'),
]

# Plain-English one-liners shown on the Accounts page when an account has no
# description of its own. Keyed like SYSTEM_ACCOUNTS.
SYSTEM_DESCRIPTIONS = {
    'cash': 'Notes and coins on hand',
    'bank': 'Money in the business bank account',
    'ar': 'What customers still owe on invoices',
    'inventory': 'The cost of soap and materials in stock',
    'ap': 'What the business still owes suppliers',
    'sales_tax': 'Sales tax collected, not yet paid over',
    'customer_credits': 'Credit owed back to customers, for example after a return',
    'loans': 'Money borrowed that still has to be paid back',
    'capital': 'Money the owner has put into the business',
    'drawings': 'Money the owner has taken out for personal use',
    'opening_equity': 'Balances brought in when the books were started',
    'sales': 'Money earned from selling soap',
    'sales_returns': 'Refunds and credits for returned goods (reduces income)',
    'cogs': 'What the soap that was sold cost to make or buy',
    'materials': 'Materials and supplies used up',
    'production_absorbed': "Offsets the value of soap made, so making stock isn't a cost",
    'stock_losses': 'Stock lost to damage or expiry',
    'inventory_adjustments': 'Stock count corrections',
    'other_expenses': "Expenses that don't fit another account",
}

# Expense category accounts get codes 6010, 6020, ... below Other expenses (6900).
_CATEGORY_CODE_FIRST = 6010
_CATEGORY_CODE_LAST = 6890
_CATEGORY_CODE_STEP = 10


def _account_model():
    from .models import Account
    return Account


def seed_chart_of_accounts(account_model=None, using=None):
    """Create any missing system account. Safe to run any number of times.

    The data migration passes its historical model and database alias;
    everywhere else call it with no arguments.
    """
    Account = account_model or _account_model()
    accounts = Account.objects.using(using) if using else Account.objects
    for key, code, name, type_ in SYSTEM_ACCOUNTS:
        accounts.get_or_create(
            key=key, defaults={'code': code, 'name': name, 'type': type_, 'is_system': True},
        )


def category_key(category):
    """'  Office Supplies ' -> 'expcat:office supplies' (case and spaces don't matter)."""
    return f"expcat:{' '.join((category or '').split()).lower()}"


def _next_category_code(Account):
    taken = set(Account.objects.values_list('code', flat=True))
    # Round numbers first (6010, 6020, ...), then any free number in between.
    candidates = list(range(_CATEGORY_CODE_FIRST, _CATEGORY_CODE_LAST + 1, _CATEGORY_CODE_STEP))
    candidates += range(_CATEGORY_CODE_FIRST - 9, _CATEGORY_CODE_LAST + 10)
    for code in candidates:
        if str(code) not in taken:
            return str(code)
    return None


def expense_account_for(category):
    """The expense account for an expense line's category, created on first use.

    "Rent", "rent " and "RENT" all share one account. A blank category, or no
    free code left, goes to Other expenses.
    """
    Account = _account_model()
    clean = ' '.join((category or '').split())
    if not clean:
        return Account.objects.get(key='other_expenses')
    key = category_key(clean)
    account = Account.objects.filter(key=key).first()
    if account:
        return account
    code = _next_category_code(Account)
    if code is None:
        return Account.objects.get(key='other_expenses')
    return Account.objects.create(
        key=key, code=code, name=clean.title()[:100], type=Account.EXPENSE,
        description='Created automatically for an expense category.',
    )
