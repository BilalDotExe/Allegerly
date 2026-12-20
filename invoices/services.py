from businesses.db import atomic
from django.core.exceptions import ValidationError
from django.utils import timezone
from core.money import money, zero_money
from .models import Invoice, Payment
from audit.services import log as audit_log
from ledger import posting


@atomic
def issue_invoice(invoice: Invoice, user, request=None):
    if invoice.status != 'draft':
        raise ValidationError("Only draft invoices can be issued.")
    if not invoice.lines.exists():
        raise ValidationError("Cannot issue an invoice with no lines.")

    for line in invoice.lines.all():
        if line.item.current_stock() < line.quantity:
            raise ValidationError(f"Not enough stock for {line.item.name}.")

    invoice.status = 'issued'
    # An invoice issued without a date is dated today.
    if not invoice.issue_date:
        invoice.issue_date = timezone.localdate()
    invoice.save(update_fields=['status', 'issue_date'])
    audit_log(user, 'invoice_issued', invoice, request=request)

    from inventory.services import create_stock_movement
    sale_movements = []
    for line in invoice.lines.all():
        sale_movements.append(create_stock_movement(
            item=line.item,
            movement_type='sale',
            quantity=-line.quantity,
            note=f"Sale via {invoice.invoice_number}",
            created_by=user,
            source=invoice,
        ))
    posting.post_invoice_issued(invoice, sale_movements, user=user)
    # Auto-mark as paid if total is zero
    if invoice.total == 0:
        invoice.status = 'paid'
        invoice.save(update_fields=['status'])
        audit_log(user, 'invoice_paid', invoice, request=request)
    return invoice


@atomic
def void_invoice(invoice: Invoice, user, reason: str, request=None):
    if invoice.status not in ('issued', 'paid'):
        raise ValidationError("Only issued or paid invoices can be voided.")

    from inventory.services import create_stock_movement
    restocked = []
    for line in invoice.lines.all():
        restocked.append(create_stock_movement(
            item=line.item,
            movement_type='adjustment',
            quantity=line.quantity,
            note=f"Reversal: void of {invoice.invoice_number} ({reason})",
            created_by=user,
            source=invoice,
        ))

    invoice.status = 'voided'
    invoice.save(update_fields=['status'])
    posting.post_invoice_voided(invoice, user=user, restock_movements=restocked)
    audit_log(user, 'invoice_voided', invoice, changes={'reason': reason}, request=request)
    return invoice


@atomic
def apply_credit(credit_note, invoice, amount, user, request=None):
    from .models import CreditApplication
    if invoice.status not in ('issued', 'paid'):
        raise ValidationError("Credit can only be applied to issued or paid invoices.")
    if credit_note.customer != invoice.customer:
        raise ValidationError("Credit note and invoice must belong to the same customer.")
    if credit_note.is_refunded:
        raise ValidationError("Cannot apply a refunded credit note.")
    if credit_note.is_applied:
        raise ValidationError("This credit note has no remaining balance.")
    if amount <= 0:
        raise ValidationError("Amount must be positive.")
    if amount > credit_note.remaining_amount:
        raise ValidationError("Amount exceeds credit note remaining balance.")
    if amount > invoice.balance_due:
        raise ValidationError("Amount exceeds invoice balance due.")

    application = CreditApplication.objects.create(
        credit_note=credit_note,
        invoice=invoice,
        amount=amount,
        created_by=user,
    )
    posting.post_credit_applied(application, user=user)

    credit_note.remaining_amount -= amount
    credit_note.save()
    audit_log(user, 'credit_applied', credit_note, changes={'amount': str(amount), 'invoice': invoice.invoice_number}, request=request)

@atomic
def record_payment(invoice: Invoice, amount, method: str, payment_date, user, note: str = '', request=None):
    if invoice.status not in ('issued', 'paid'):
        raise ValidationError("Cannot record payment on a draft or voided invoice.")
    if amount <= 0:
        raise ValidationError("Payment amount must be positive.")
    if amount > invoice.balance_due:
        raise ValidationError("Payment exceeds invoice balance due.")

    payment = Payment.objects.create(
        invoice=invoice,
        amount=amount,
        method=method,
        payment_date=payment_date,
        note=note,
        created_by=user,
    )

    posting.post_payment(payment, user=user)
    audit_log(user, 'payment_recorded', payment, changes={'amount': str(amount), 'method': method}, request=request)

    if invoice.balance_due <= 0:
        invoice.status = 'paid'
        invoice.save(update_fields=['status'])
        audit_log(user, 'invoice_paid', invoice, request=request)

    return payment


@atomic
def refund_credit(credit_note, method, refund_date, user, request=None):
    """Pay a credit note's unused balance back to the customer.

    Works on any credit note that is not refunded yet and still has money left
    on it, including one that was partly applied to an invoice: only the
    remaining amount is refunded.
    """
    if credit_note.is_refunded:
        raise ValidationError("This credit note has already been refunded.")
    amount = money(credit_note.remaining_amount)
    if amount <= 0:
        raise ValidationError("This credit note has no remaining balance to refund.")

    credit_note.is_refunded = True
    credit_note.refund_method = method
    credit_note.refund_date = refund_date
    credit_note.remaining_amount = zero_money()
    credit_note.save()
    posting.post_credit_refunded(credit_note, amount, user=user)
    audit_log(user, 'credit_refunded', credit_note,
              changes={'method': method, 'amount': str(amount)}, request=request)
    return credit_note


def open_invoices_oldest_first(customer):
    """Issued invoices that still owe money, oldest first (the order a payment is applied in)."""
    invoices = Invoice.objects.filter(customer=customer, status='issued').order_by(
        'issue_date', 'created_at', 'pk'
    )
    return [inv for inv in invoices if inv.balance_due > 0]


def allocate_oldest_first(invoices, amount):
    """Split `amount` across `invoices` in order, filling each balance before moving on.

    Returns ({invoice.pk: portion}, leftover). Leftover is whatever the invoices could not absorb.
    """
    remaining = money(amount)
    allocation = {}
    for invoice in invoices:
        if remaining <= 0:
            break
        portion = min(remaining, invoice.balance_due)
        allocation[invoice.pk] = portion
        remaining -= portion
    return allocation, remaining


@atomic
def record_customer_payment(customer, allocation, method, payment_date, user, note='', request=None):
    """Record one payment per invoice for `allocation` ({invoice: amount}), all or nothing."""
    payments = []
    for invoice, amount in allocation.items():
        if invoice.customer_id != customer.pk:
            raise ValidationError("Invoice does not belong to this customer.")
        payments.append(record_payment(
            invoice=invoice, amount=amount, method=method, payment_date=payment_date,
            user=user, note=note, request=request,
        ))
    return payments
