"""Aggregations behind the dashboard charts. A handful of queries, no per-row N+1."""

import calendar
from collections import defaultdict
from decimal import Decimal

from django.db.models import Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from core.charts import (
    column_chart, delta, fmt_money, month_key, month_starts, rank_bars, segments,
)
from core.money import money
from damages.models import DamageReport
from expenses.models import ExpenseLine
from inventory.models import ExpiryWriteOff, Item
from invoices.models import (
    _LINE_TOTAL, CreditApplication, CreditNote, Invoice, InvoiceLine, Payment,
)
from purchasing.models import PurchaseOrder
from returns.models import ReturnRecord

RANGES = (3, 6, 12)
LIVE = ("issued", "paid")
ZERO = Decimal("0.00")


def parse_range(raw):
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 6
    return value if value in RANGES else 6


def _invoice_rows():
    """Issued/paid invoices with computed total and balance, using 4 queries total."""
    invoices = list(
        Invoice.objects.filter(status__in=LIVE).values(
            "id", "customer_id", "customer__name", "issue_date", "due_date", "tax_percent",
        )
    )
    subtotals = dict(
        InvoiceLine.objects.filter(invoice__status__in=LIVE)
        .values_list("invoice_id").annotate(s=Sum(_LINE_TOTAL))
    )
    paid = dict(
        Payment.objects.filter(is_voided=False, invoice__status__in=LIVE)
        .values_list("invoice_id").annotate(s=Sum("amount"))
    )
    credits = dict(
        CreditApplication.objects.filter(invoice__status__in=LIVE)
        .values_list("invoice_id").annotate(s=Sum("amount"))
    )
    rows = []
    for inv in invoices:
        subtotal = money(subtotals.get(inv["id"], ZERO))
        tax = money(subtotal * (inv["tax_percent"] or Decimal("0")) / Decimal("100"))
        total = subtotal + tax
        balance = money(total - money(paid.get(inv["id"], ZERO)) - money(credits.get(inv["id"], ZERO)))
        rows.append({**inv, "total": total, "balance": balance})
    return rows


def _by_month(pairs):
    """Sum (date, amount) pairs into {(y, m): Decimal}."""
    out = defaultdict(lambda: ZERO)
    for d, amount in pairs:
        if d is not None:
            out[month_key(d)] += Decimal(amount)
    return out


def _sum_between(pairs, first, last):
    """Sum (date, amount) pairs dated first..last inclusive."""
    return sum((Decimal(a) for d, a in pairs if d is not None and first <= d <= last), ZERO)


def _same_point_last_month(today):
    """(first, last) of last month, cut off at today's day-of-month.

    Month-to-date figures are compared against this, not the whole of last
    month, or every month looks like a drop until the last few days.
    """
    first = month_starts(today, 2)[0]
    last_day = calendar.monthrange(first.year, first.month)[1]
    return first, first.replace(day=min(today.day, last_day))


# Expenses are one entity, so every category is a shade of the expense hue (the same
# orange as in Cash flow): full, deeper, lighter. The rest share "Other" in grey.
EXPENSE_TONES = ("warn2", "warn2-deep", "warn2-soft")


def _expense_series(rows):
    """Chart series for expenses by category: the biggest four, then everything else
    as "Other". `rows` are (date, category, amount); "rent" and "Rent" are one category."""
    totals, labels = defaultdict(lambda: ZERO), {}
    for _, category, amount in rows:
        key = (category or "").strip().lower()
        labels.setdefault(key, (category or "").strip() or "Uncategorised")
        totals[key] += amount
    ranked = [key for key, _ in sorted(totals.items(), key=lambda kv: kv[1], reverse=True)]
    # One category left over gets shown by name rather than as an "Other" of one.
    top = ranked if len(ranked) <= len(EXPENSE_TONES) + 1 else ranked[:len(EXPENSE_TONES)]
    buckets = {key: [] for key in top}
    other = []
    for d, category, amount in rows:
        key = (category or "").strip().lower()
        (buckets[key] if key in buckets else other).append((d, amount))
    tones = EXPENSE_TONES + ("muted",)   # a fourth category, when it is the only one left over
    series = [{"key": f"c{i}", "label": labels[key], "tone": tones[i], "values": _by_month(buckets[key])}
              for i, key in enumerate(top)]
    if other:
        series.append({"key": "other", "label": "Other", "tone": "muted", "values": _by_month(other)})
    return series


def _ageing(rows, today):
    buckets = [("Current", ZERO, "ok"), ("1–30 days", ZERO, "warn"),
               ("31–60 days", ZERO, "warn2"), ("61–90 days", ZERO, "bad"),
               ("90+ days", ZERO, "bad2")]
    totals = [ZERO] * 5
    overdue = ZERO
    for r in rows:
        if r["balance"] <= 0:
            continue
        days = (today - r["due_date"]).days if r["due_date"] else 0
        idx = 0 if days <= 0 else 1 if days <= 30 else 2 if days <= 60 else 3 if days <= 90 else 4
        totals[idx] += r["balance"]
        if idx:
            overdue += r["balance"]
    items = [{"label": b[0], "value": totals[i], "tone": b[2]} for i, b in enumerate(buckets)]
    return items, sum(totals, ZERO), overdue


def build_employee_dashboard(today=None):
    """A trimmed landing page for the Employee role.

    No customer names, revenue rankings or stock data — Employee accounts
    can't reach the Customers or Items screens, so the dashboard shouldn't
    surface that data either. Just counts and totals from the four areas
    they do work in: invoices, purchase orders, returns, damage reports.
    """
    today = today or timezone.localdate()
    month_start = today.replace(day=1)

    open_invoices = [inv for inv in Invoice.objects.filter(status__in=LIVE) if inv.balance_due > 0]
    outstanding_total = sum((inv.balance_due for inv in open_invoices), ZERO)
    draft_invoice_count = Invoice.objects.filter(status="draft").count()

    open_orders = list(PurchaseOrder.objects.filter(status__in=("draft", "ordered", "partial")))
    payable_total = sum(
        (po.balance_due for po in open_orders if po.status != "draft"), ZERO
    )

    return {
        "open_invoice_count": len(open_invoices),
        "outstanding_total": fmt_money(outstanding_total),
        "draft_invoice_count": draft_invoice_count,
        "open_order_count": len(open_orders),
        "payable_total": fmt_money(payable_total),
        "damages_this_month": DamageReport.objects.filter(date_reported__gte=month_start).count(),
        "returns_this_month": ReturnRecord.objects.filter(date_returned__gte=month_start).count(),
    }


def build_dashboard(range_months=6, today=None):
    today = today or timezone.localdate()
    months = month_starts(today, range_months)
    start = months[0]
    this_k = month_key(months[-1])
    prev_first, prev_last = _same_point_last_month(today)

    rows = _invoice_rows()

    # ---- Sales (invoice totals by issue month) ----
    sale_pairs = [(r["issue_date"], r["total"]) for r in rows if r["issue_date"]]
    sales = _by_month(sale_pairs)

    # ---- Cash flow ----
    # Payments on voided invoices are left out, as in customer balances and the invoice list.
    payment_pairs = list(
        Payment.objects.filter(is_voided=False, invoice__status__in=LIVE, payment_date__gte=start)
        .values_list("payment_date", "amount")
    )
    money_in = _by_month(payment_pairs)
    # A refund pays out what was left on the note: its amount minus any credit already
    # applied to invoices (a partly used note refunds only the rest).
    money_out = _by_month(
        (d, amount - applied) for d, amount, applied in
        CreditNote.objects.filter(is_refunded=True, refund_date__gte=start)
        .annotate(applied=Coalesce(Sum("applications__amount"), ZERO))
        .values_list("refund_date", "amount", "applied")
    )

    # ---- Expenses (by expense date; future-dated ones aren't spent yet) ----
    expense_rows = list(
        ExpenseLine.objects.filter(report__report_date__gte=start, report__report_date__lte=today)
        .values_list("report__report_date", "category", "amount")
    )
    expense_pairs = [(d, amount) for d, _, amount in expense_rows]
    expenses = _by_month(expense_pairs)

    # ---- Losses ----
    damage_pairs = [
        (d, qty * cost) for d, qty, cost in DamageReport.objects.filter(date_reported__gte=start)
        .values_list("date_reported", "quantity", "item__cost_price")
    ]
    expiry_pairs = [
        (d, qty * cost) for d, qty, cost in ExpiryWriteOff.objects.filter(date_noticed__gte=start)
        .values_list("date_noticed", "quantity", "item__cost_price")
    ]
    # Returns are valued at cost too, so the three stacked losses share one unit. Only
    # returns that can't go back on the shelf are a loss; restocked ones cost nothing.
    return_pairs = [
        (d, qty * cost) for d, qty, cost in ReturnRecord.objects.filter(
            is_restockable=False, date_returned__gte=start)
        .values_list("date_returned", "quantity", "invoice_line__item__cost_price")
    ]
    damage, expiry, returns = _by_month(damage_pairs), _by_month(expiry_pairs), _by_month(return_pairs)

    # ---- Receivables ageing ----
    ageing_items, receivables, overdue = _ageing(rows, today)

    # ---- Top customers / items (inside the selected window) ----
    cust = defaultdict(lambda: ZERO)
    for r in rows:
        if r["issue_date"] and r["issue_date"] >= start:
            cust[(r["customer_id"], r["customer__name"])] += r["total"]
    top_customers = sorted(cust.items(), key=lambda kv: kv[1], reverse=True)[:5]
    top_items = (
        InvoiceLine.objects.filter(invoice__status__in=LIVE, invoice__issue_date__gte=start)
        .values("item__name").annotate(rev=Sum(_LINE_TOTAL)).order_by("-rev")[:5]
    )

    # ---- Stock health ----
    stock_counts = {"ok": 0, "low": 0, "out": 0}
    for stock, reorder in Item.objects.filter(is_active=True).annotate(
        stock=Coalesce(Sum("movements__quantity"), 0)
    ).values_list("stock", "reorder_level"):
        stock_counts["out" if stock <= 0 else "low" if stock <= reorder else "ok"] += 1

    # ---- KPIs (month to date, against the same point last month) ----
    rev_now = sales.get(this_k, ZERO)
    rev_prev = _sum_between(sale_pairs, prev_first, prev_last)
    loss_now = damage.get(this_k, ZERO) + expiry.get(this_k, ZERO) + returns.get(this_k, ZERO)
    loss_prev = _sum_between(damage_pairs + expiry_pairs + return_pairs, prev_first, prev_last)
    cash_now = money_in.get(this_k, ZERO)
    cash_prev = _sum_between(payment_pairs, prev_first, prev_last)
    exp_now = expenses.get(this_k, ZERO)
    exp_prev = _sum_between(expense_pairs, prev_first, prev_last)
    open_count = sum(1 for r in rows if r["balance"] > 0)

    kpis = [
        {"label": "Revenue", "value": fmt_money(rev_now), "delta": delta(rev_now, rev_prev),
         "good_up": True, "foot": f"was {fmt_money(rev_prev)}"},
        {"label": "Cash received", "value": fmt_money(cash_now), "delta": delta(cash_now, cash_prev),
         "good_up": True, "foot": f"was {fmt_money(cash_prev)}"},
        {"label": "Expenses", "value": fmt_money(exp_now), "delta": delta(exp_now, exp_prev),
         "good_up": False, "foot": f"was {fmt_money(exp_prev)}"},
        {"label": "Outstanding", "value": fmt_money(receivables), "delta": None,
         "flag": f"{fmt_money(overdue)} overdue" if overdue > 0 else None,
         "foot": f"{open_count} open"},
        {"label": "Stock loss", "value": fmt_money(loss_now), "delta": delta(loss_now, loss_prev),
         "good_up": False, "foot": f"was {fmt_money(loss_prev)}"},
    ]

    return {
        "invoice_rows": rows,  # reused by the view for the outstanding table
        "range_months": range_months,
        "ranges": RANGES,
        "kpis": kpis,
        "sales_chart": column_chart(
            months, [{"key": "sales", "label": "Invoiced", "tone": "accent", "values": sales}],
            today=today),
        "cash_chart": column_chart(
            months,
            [{"key": "in", "label": "Money in", "tone": "accent", "values": money_in},
             {"key": "out", "label": "Refunds out", "tone": "warn", "values": money_out},
             {"key": "exp", "label": "Expenses", "tone": "warn2", "values": expenses}],
            today=today),
        "expense_chart": column_chart(months, _expense_series(expense_rows), stacked=True, today=today),
        "loss_chart": column_chart(
            months,
            # Side-by-side bars like Cash flow, one plain palette tone per kind of loss.
            [{"key": "dmg", "label": "Damaged", "tone": "bad", "values": damage},
             {"key": "exp", "label": "Expired", "tone": "warn", "values": expiry},
             {"key": "ret", "label": "Returned", "tone": "info", "values": returns}],
            today=today),
        # Ageing only adds something when the balance is split across buckets;
        # with one bucket the table's "days overdue" already says it.
        "ageing_bars": rank_bars(ageing_items) if sum(1 for i in ageing_items if i["value"] > 0) > 1 else [],
        "receivables_total": fmt_money(receivables),
        "top_customers": rank_bars([
            {"label": name, "value": value} for (_, name), value in top_customers
        ]),
        "top_items": rank_bars([
            {"label": r["item__name"], "value": money(r["rev"] or ZERO)} for r in top_items
        ]),
        "stock_health": segments([
            {"label": "In stock", "value": stock_counts["ok"], "tone": "ok"},
            {"label": "Low", "value": stock_counts["low"], "tone": "warn"},
            {"label": "Out", "value": stock_counts["out"], "tone": "bad"},
        ]),
    }
