from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib import messages
from .models import Item, StockMovement, ExpiryWriteOff
from .forms import ItemForm, ExpiryWriteOffForm, StockAdjustmentForm
from django.core.exceptions import ValidationError
from inventory.services import adjust_stock, log_expiry, update_item
from core.pagination import paginate
from core.permissions import FULL_ACCESS_GROUPS, group_required
from reports.utils import export_csv


@group_required(*FULL_ACCESS_GROUPS)
def item_list(request):
    items = Item.objects.order_by("name")
    export_params = request.GET.copy()
    export_params["export"] = "csv"
    export_query = export_params.urlencode()
    if request.GET.get("export") == "csv":
        return export_csv(
            "items.csv",
            ["SKU", "Name", "Cost Price", "Sale Price", "Stock", "Reorder Level", "Status"],
            [[
                item.sku,
                item.name,
                item.cost_price,
                item.sale_price,
                item.current_stock(),
                item.reorder_level,
                "Active" if item.is_active else "Inactive",
            ] for item in items],
        )
    page_obj, pagination_query = paginate(request, items)
    return render(request, "inventory/list.html", {
        "page_obj": page_obj,
        "pagination_query": pagination_query,
        "export_query": export_query,
    })


@group_required(*FULL_ACCESS_GROUPS)
def item_create(request):
    form = ItemForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Item created.")
        return redirect("inventory:list")
    return render(request, "inventory/form.html", {"form": form, "title": "New Item"})


@group_required(*FULL_ACCESS_GROUPS)
def item_detail(request, pk):
    item = get_object_or_404(Item, pk=pk)
    movements = item.movements.select_related("created_by").order_by("-created_at")[:50]
    return render(request, "inventory/detail.html", {"item": item, "movements": movements})


@group_required(*FULL_ACCESS_GROUPS)
def item_edit(request, pk):
    item = get_object_or_404(Item, pk=pk)
    form = ItemForm(request.POST or None, instance=item)
    if request.method == "POST" and form.is_valid():
        update_item(form, request.user, request=request)
        messages.success(request, "Item updated.")
        return redirect("inventory:detail", pk=pk)
    return render(request, "inventory/form.html", {"form": form, "title": "Edit Item"})


@group_required(*FULL_ACCESS_GROUPS)
def movements_list(request):
    movements = StockMovement.objects.select_related("item", "created_by").order_by("-created_at")
    export_params = request.GET.copy()
    export_params["export"] = "csv"
    export_query = export_params.urlencode()
    if request.GET.get("export") == "csv":
        # The export is the whole history; only the screen is paged.
        return export_csv(
            "stock_movements.csv",
            ["Date", "Item SKU", "Type", "Quantity", "Note", "By"],
            [[
                movement.created_at.strftime("%Y-%m-%d %H:%M"),
                movement.item.sku,
                movement.get_movement_type_display(),
                movement.quantity,
                movement.note,
                movement.created_by,
            ] for movement in movements.iterator()],
        )
    page_obj, pagination_query = paginate(request, movements)
    return render(request, "inventory/movements.html", {
        "page_obj": page_obj,
        "pagination_query": pagination_query,
        "export_query": export_query,
    })


@group_required(*FULL_ACCESS_GROUPS)
def expiry_list(request):
    writeoffs = ExpiryWriteOff.objects.select_related("item", "created_by").order_by("-created_at")
    export_params = request.GET.copy()
    export_params["export"] = "csv"
    export_query = export_params.urlencode()
    if request.GET.get("export") == "csv":
        return export_csv(
            "expiry_writeoffs.csv",
            ["Date Noticed", "Item", "Quantity", "Loss Value", "Note", "By"],
            [[
                writeoff.date_noticed,
                writeoff.item.sku,
                writeoff.quantity,
                writeoff.loss_value,
                writeoff.note,
                writeoff.created_by,
            ] for writeoff in writeoffs],
        )
    page_obj, pagination_query = paginate(request, writeoffs)
    return render(request, "inventory/expiry_list.html", {
        "page_obj": page_obj,
        "pagination_query": pagination_query,
        "export_query": export_query,
    })


@group_required(*FULL_ACCESS_GROUPS)
def expiry_create(request):
    # The dashboard's "Write off" link passes the item and batch code.
    initial = {}
    if request.GET.get("item", "").isdigit():
        initial["item"] = int(request.GET["item"])
    if request.GET.get("batch"):
        initial["note"] = f"Expired batch {request.GET['batch'][:50]}"
    form = ExpiryWriteOffForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            # The service also takes the stock out and posts the loss to the journal.
            log_expiry(
                item=data["item"], quantity=data["quantity"], date_noticed=data["date_noticed"],
                created_by=request.user, note=data.get("note") or "", request=request,
            )
        except (ValueError, ValidationError) as error:
            # Both possible errors are about the quantity, and that field shows its errors.
            form.add_error("quantity", error.messages[0] if isinstance(error, ValidationError) else str(error))
        else:
            messages.success(request, "Expiry write-off recorded.")
            return redirect("inventory:expiry_list")
    return render(request, "inventory/expiry_form.html", {"form": form, "title": "New Expiry Write-off"})


@login_required
@permission_required("inventory.add_stockmovement", raise_exception=True)
def stock_adjust(request):
    form = StockAdjustmentForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        adjust_stock(
        item=form.cleaned_data["item"],
        quantity=form.cleaned_data["quantity"],
        reason=form.cleaned_data["note"],
        created_by=request.user,
    )
        messages.success(request, "Stock adjusted.")
        return redirect("inventory:list")
    return render(request, "inventory/adjust.html", {"form": form, "title": "Manual Stock Adjustment"})
