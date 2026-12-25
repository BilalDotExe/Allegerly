"""Queries behind the owner's Home page: what needs attention and recent activity.

Every row is a count (and sometimes a total) from a few bulk queries, so the
page stays cheap no matter how many invoices, items or vendors there are.
"""

from collections import defaultdict
from decimal import Decimal

from django.db.models import Count, Sum
from django.db.models.functions import Coalesce
from django.urls import reverse

from audit.models import AuditLog
from core.charts import fmt_money
from core.money import money
from core.utils import get_expiring_batches
from inventory.models import Item
from invoices.models import CreditNote, Invoice
from purchasing.models import _LINE_TOTAL as PO_LINE_TOTAL, PurchaseOrder, PurchaseOrderLine, PurchasePayment

from .dashboard_data import _invoice_rows

ZERO = Decimal("0.00")


def _plural(count, word, plural=None):
    return f"{count} {word if count == 1 else (plural or word + 's')}"


def _vendor_balances():
    """{vendor_id: what we still owe}, the same sum as Vendor.outstanding_payable()
    but for every vendor at once (3 queries instead of several per order)."""
    orders = list(PurchaseOrder.objects.filter(status__in=("ordered", "partial", "received"))
                  .values("id", "vendor_id", "tax_percent", "shipping_cost"))
    ids = [o["id"] for o in orders]
    subtotals = dict(PurchaseOrderLine.objects.filter(purchase_order_id__in=ids)
                     .values_list("purchase_order_id").annotate(s=Sum(PO_LINE_TOTAL)))
    paid = dict(PurchasePayment.objects.filter(purchase_order_id__in=ids)
                .values_list("purchase_order_id").annotate(s=Sum("amount")))
    owed = defaultdict(lambda: ZERO)
    for o in orders:
        subtotal = money(subtotals.get(o["id"]) or ZERO)
        tax = money(subtotal * (o["tax_percent"] or ZERO) / Decimal("100"))
        total = money(subtotal + tax + (o["shipping_cost"] or ZERO))
        owed[o["vendor_id"]] += money(total - money(paid.get(o["id"]) or ZERO))
    return owed


def build_attention(today):
    """Rows for the "Needs attention" panel. Only rows with something in them are returned."""
    rows = []

    overdue = [r for r in _invoice_rows()
               if r["balance"] > 0 and r["due_date"] and r["due_date"] < today]
    if overdue:
        total = sum((r["balance"] for r in overdue), ZERO)
        rows.append({"icon": "fa-file-invoice-dollar", "tone": "bad",
                     "label": _plural(len(overdue), "overdue invoice"), "detail": fmt_money(total),
                     "href": reverse("invoices:list"), "action": "Invoices"})

    stock = list(Item.objects.filter(is_active=True).annotate(
        stock=Coalesce(Sum("movements__quantity"), 0)).values_list("stock", "reorder_level"))
    out = sum(1 for qty, _ in stock if qty <= 0)
    low = sum(1 for qty, reorder in stock if 0 < qty <= reorder)
    if out or low:
        parts = [f"{low} low" if low else "", f"{out} out of stock" if out else ""]
        rows.append({"icon": "fa-boxes-stacked", "tone": "bad" if out else "warn",
                     "label": _plural(low + out, "item") + " to reorder",
                     "detail": ", ".join(p for p in parts if p),
                     "href": reverse("inventory:list"), "action": "Items"})

    expiry_dates = list(get_expiring_batches(days=7, past_days=30).values_list("expiry_date", flat=True))
    if expiry_dates:
        expired = sum(1 for d in expiry_dates if d <= today)
        parts = [f"{expired} expired" if expired else "",
                 f"{len(expiry_dates) - expired} within 7 days" if len(expiry_dates) > expired else ""]
        rows.append({"icon": "fa-hourglass-end", "tone": "bad" if expired else "warn",
                     "label": _plural(len(expiry_dates), "batch", "batches") + " expiring",
                     "detail": ", ".join(p for p in parts if p),
                     "href": reverse("production:list"), "action": "Batches"})

    drafts = Invoice.objects.filter(status="draft").count()
    if drafts:
        rows.append({"icon": "fa-file-pen", "tone": "neutral",
                     "label": _plural(drafts, "draft invoice") + " not issued", "detail": "",
                     "href": reverse("invoices:list"), "action": "Invoices"})

    waiting = PurchaseOrder.objects.filter(status__in=("ordered", "partial")).count()
    if waiting:
        rows.append({"icon": "fa-truck-ramp-box", "tone": "info",
                     "label": _plural(waiting, "purchase order") + " waiting for goods", "detail": "",
                     "href": reverse("purchasing:list"), "action": "Orders"})

    owed = [amount for amount in _vendor_balances().values() if amount > 0]
    if owed:
        rows.append({"icon": "fa-truck", "tone": "warn",
                     "label": _plural(len(owed), "vendor") + " to pay", "detail": fmt_money(sum(owed, ZERO)),
                     "href": reverse("vendors:list"), "action": "Vendors"})

    credits = CreditNote.objects.filter(remaining_amount__gt=0, is_refunded=False).aggregate(
        n=Count("id"), total=Coalesce(Sum("remaining_amount"), ZERO))
    if credits["n"]:
        rows.append({"icon": "fa-receipt", "tone": "info",
                     "label": _plural(credits["n"], "unused customer credit"), "detail": fmt_money(credits["total"]),
                     "href": reverse("invoices:credit_list"), "action": "Credits"})

    return rows


# Sign-ins and sign-outs fill the audit log but aren't business activity.
SESSION_ACTIONS = ("user_logged_in", "user_logged_out", "login_failed")


def recent_activity(limit=8):
    entries = list(
        AuditLog.objects.exclude(action__in=SESSION_ACTIONS)
        .select_related("user").order_by("-timestamp")[:limit]
    )
    for entry in entries:
        # "po_closed_short" -> "PO closed short"
        label = entry.action.replace("_", " ").capitalize()
        entry.label = "PO" + label[2:] if label.startswith("Po ") else label
    return entries
