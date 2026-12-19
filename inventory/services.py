from businesses.db import atomic
from .models import NEGATIVE_MOVEMENT_TYPES, POSITIVE_MOVEMENT_TYPES, Item, StockMovement
from audit.services import log as audit_log
from ledger import posting


@atomic
def create_stock_movement(item, movement_type, quantity, note, created_by, source=None):
    if movement_type in NEGATIVE_MOVEMENT_TYPES and quantity > 0:
        raise ValueError(f"{movement_type} movements must be negative.")
    if movement_type in POSITIVE_MOVEMENT_TYPES and quantity < 0:
        raise ValueError(f"{movement_type} movements must be positive.")

    movement = StockMovement(
        item=item,
        movement_type=movement_type,
        quantity=quantity,
        note=note,
        created_by=created_by,
        # Snapshot of the standard cost; the journal values the movement with it.
        unit_cost=item.cost_price,
    )
    if source is not None:
        from django.contrib.contenttypes.models import ContentType
        movement.content_type = ContentType.objects.get_for_model(source)
        movement.object_id = source.pk

    movement.full_clean()
    movement.save()
    return movement

@atomic
def log_expiry(item, quantity, date_noticed, created_by, note='', request=None):
    if quantity <= 0:
        raise ValueError("Expiry quantity must be positive.")
    if item.current_stock() < quantity:
        raise ValueError("Not enough stock to write off this quantity.")

    from .models import ExpiryWriteOff
    writeoff = ExpiryWriteOff.objects.create(
        item=item,
        quantity=quantity,
        date_noticed=date_noticed,
        note=note,
        created_by=created_by,
    )

    movement = create_stock_movement(
        item=item,
        movement_type='expired',
        quantity=-quantity,
        note=f"Expiry write-off #{writeoff.id}",
        created_by=created_by,
        source=writeoff,
    )
    posting.post_expiry(writeoff, movement, user=created_by)
    audit_log(created_by, 'expiry_logged', writeoff, request=request)
    return writeoff


@atomic
def adjust_stock(item, quantity, reason, created_by, request=None):
    if quantity == 0:
        raise ValueError("Adjustment quantity cannot be zero.")
    if not reason:
        raise ValueError("A reason is required for manual stock adjustments.")

    movement = create_stock_movement(
        item=item,
        movement_type='adjustment',
        quantity=quantity,
        note=reason,
        created_by=created_by,
    )
    posting.post_stock_adjustment(movement, user=created_by)
    audit_log(
        created_by,
        'stock_adjusted',
        movement,
        changes={'item': str(item), 'quantity': str(quantity), 'reason': reason},
        request=request,
    )
    return movement


@atomic
def update_item(form, user, request=None):
    """Save an item edit. If the cost price changed, revalue the stock on hand in the journal."""
    old_cost = Item.objects.get(pk=form.instance.pk).cost_price
    item = form.save()
    if item.cost_price != old_cost:
        stock = item.current_stock()
        if stock:
            posting.post_revaluation(item, old_cost, item.cost_price, stock, user=user)
    if form.changed_data:
        changes = {'fields': list(form.changed_data)}
        if item.cost_price != old_cost:
            changes['cost_price'] = f'{old_cost} -> {item.cost_price}'
        audit_log(user, 'item_updated', item, changes=changes, request=request)
    return item
