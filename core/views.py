from django.contrib import messages
from django.contrib.auth.models import Group, User
from django.contrib.auth.views import LoginView, LogoutView
from django.db.models import ProtectedError, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from businesses.forms import BusinessLoginForm
from businesses.middleware import BUSINESS_SESSION_KEY
from businesses.models import Business
from inventory.models import Item
from .forms import CompanyProfileForm, EmployeeCreateForm, EmployeePasswordResetForm
from .models import CompanyProfile
from .permissions import (
    ALL_GROUPS, GROUP_ADMIN, GROUP_EMPLOYEE, group_required, is_employee, superuser_required,
)
from invoices.models import Invoice
from .dashboard_data import build_dashboard, build_employee_dashboard, parse_range
from .home_data import build_attention, recent_activity
from .utils import generate_temp_password, get_expiring_batches


class OmniLedgerLoginView(LoginView):
    template_name = 'registration/login.html'
    authentication_form = BusinessLoginForm

    def form_valid(self, form):
        response = super().form_valid(form)
        # BusinessMiddleware signs out any session that doesn't name a business,
        # so the business found from the username must be stored on login.
        if form.business_obj:
            self.request.session[BUSINESS_SESSION_KEY] = form.business_obj.slug
        return response


class OmniLedgerLogoutView(LogoutView):
    next_page = 'login'


@group_required(GROUP_ADMIN)
def account_settings(request):
    profile = CompanyProfile.load()
    # A profile nobody has edited still holds the model's placeholder name; start
    # from the business's real name so saving other fields never renames the top bar.
    if request.business and profile.name == CompanyProfile._meta.get_field("name").default:
        profile.name = request.business.name
    form = CompanyProfileForm(request.POST or None, instance=profile)
    if request.method == "POST" and form.is_valid():
        profile = form.save()
        # The top bar shows Business.name (control database); invoices print
        # CompanyProfile.name (this business's database). Keep them the same name.
        if request.business and request.business.name != profile.name:
            Business.objects.filter(pk=request.business.pk).update(name=profile.name)
        messages.success(request, "Company settings saved.")
        return redirect("account_settings")
    return render(request, "core/account_settings.html", {"form": form})


def _employee_accounts():
    # is_superuser=False is deliberate, not redundant with the Employee-group
    # filter: a superuser who was also (for whatever reason) added to the
    # Employee group must never show up here to be deactivated or deleted —
    # that would lock the account owner out of their own login.
    return User.objects.filter(groups__name=GROUP_EMPLOYEE, is_superuser=False)


@superuser_required
def employee_list(request):
    employees = _employee_accounts().order_by("username")
    # One-time reveal: popped from the session so a refresh never shows it twice.
    reveal = request.session.pop("reveal_password", None)
    reveal_employee = None
    reveal_password = None
    if reveal:
        reveal_employee = next((e for e in employees if e.pk == reveal.get("user_id")), None)
        reveal_password = reveal.get("password") if reveal_employee else None
    return render(request, "core/employee_list.html", {
        "employees": employees,
        "reveal_password": reveal_password,
        "reveal_employee": reveal_employee,
    })


@superuser_required
def employee_create(request):
    business = getattr(request, "business", None)
    form = EmployeeCreateForm(request.POST or None, suffix=business.suffix if business else "")
    if request.method == "POST" and form.is_valid():
        password = form.cleaned_data["password"] or generate_temp_password()
        employee = User.objects.create_user(
            username=form.cleaned_data["username"],
            first_name=form.cleaned_data["first_name"],
            last_name=form.cleaned_data["last_name"],
            password=password,
        )
        employee_group, _ = Group.objects.get_or_create(name=GROUP_EMPLOYEE)
        employee.groups.add(employee_group)
        request.session["reveal_password"] = {"user_id": employee.pk, "password": password}
        messages.success(request, f'Employee account "{employee.username}" created.')
        return redirect("employee_list")
    return render(request, "core/employee_form.html", {"form": form, "title": "New Employee Account"})


@superuser_required
def employee_reset_password(request, pk):
    employee = get_object_or_404(_employee_accounts(), pk=pk)
    form = EmployeePasswordResetForm(request.POST or None, employee=employee)
    if request.method == "POST" and form.is_valid():
        password = form.cleaned_data["password"] or generate_temp_password()
        employee.set_password(password)
        employee.save(update_fields=["password"])
        request.session["reveal_password"] = {"user_id": employee.pk, "password": password}
        messages.success(request, f'Password reset for "{employee.username}".')
        return redirect("employee_list")
    return render(request, "core/employee_password_form.html", {"form": form, "employee": employee})


@superuser_required
@require_POST
def employee_toggle_active(request, pk):
    employee = get_object_or_404(_employee_accounts(), pk=pk)
    employee.is_active = not employee.is_active
    employee.save(update_fields=["is_active"])
    messages.success(
        request,
        f'Employee account "{employee.username}" '
        f'{"reactivated" if employee.is_active else "deactivated"}.',
    )
    return redirect("employee_list")


@superuser_required
@require_POST
def employee_delete(request, pk):
    employee = get_object_or_404(_employee_accounts(), pk=pk)
    username = employee.username
    try:
        employee.delete()
        messages.success(request, f'Employee account "{username}" deleted.')
    except ProtectedError:
        # Append-only records (invoices, POs, returns, damage reports) block
        # deleting whoever created them — deactivating keeps that history intact.
        messages.error(
            request,
            f'"{username}" has created records (invoices, purchase orders, returns or '
            f'damage reports) and can\'t be deleted. Deactivate the account instead.',
        )
    return redirect("employee_list")


@group_required(*ALL_GROUPS)
def dashboard(request):
    if is_employee(request.user):
        return render(request, "core/dashboard_employee.html", build_employee_dashboard())
    if request.user.is_superuser:
        return _owner_home(request)
    return render(request, "core/dashboard.html", _dashboard_context(request, show_attention=True))


@superuser_required
def analytics(request):
    """The owner's charts and KPIs. "Needs attention" lives on their Home page instead."""
    return render(request, "core/dashboard.html", _dashboard_context(request, show_attention=False))


def _owner_home(request):
    from ledger.reports import money_snapshot, opening_balances_row
    today = timezone.localdate()
    money_tiles = money_snapshot()
    attention_rows = build_attention(today)
    opening_row = opening_balances_row(money_tiles)
    if opening_row:
        attention_rows.insert(0, opening_row)
    return render(request, "core/home.html", {
        "today": today,
        "money_tiles": money_tiles,
        "attention_rows": attention_rows,
        "recent_activity": recent_activity(),
    })


def _dashboard_context(request, show_attention):
    today = timezone.localdate()
    context = build_dashboard(parse_range(request.GET.get("range")), today)
    invoice_rows = context.pop("invoice_rows")

    month = today.strftime("%b")
    context["period_label"] = (f"{month} 1, {today.year}" if today.day == 1
                               else f"{month} 1–{today.day}, {today.year}")
    context["show_attention"] = show_attention
    context["page_title"] = "Dashboard" if show_attention else "Analytics"
    if not show_attention:
        return context

    # Stock and balances come from bulk queries; item.current_stock() and
    # invoice.balance_due each cost queries per row, which adds up on the Pi.
    items = Item.objects.filter(is_active=True).annotate(stock=Coalesce(Sum("movements__quantity"), 0)).order_by("name")
    low_stock_items = [item for item in items if item.stock <= item.reorder_level]

    open_rows = sorted(
        (r for r in invoice_rows if r["balance"] > 0),
        key=lambda r: (r["due_date"] is None, r["due_date"] or today),
    )
    shown = Invoice.objects.select_related("customer").in_bulk([r["id"] for r in open_rows[:6]])
    outstanding_invoices = []
    for row in open_rows[:6]:
        invoice = shown[row["id"]]
        invoice.balance = row["balance"]
        invoice.days_overdue = max((today - row["due_date"]).days, 0) if row["due_date"] else 0
        outstanding_invoices.append(invoice)

    expiring_batches = list(get_expiring_batches(past_days=30).select_related("item")[:6])
    for batch in expiring_batches:
        batch.days_left = (batch.expiry_date - today).days
        batch.days_ago = -batch.days_left

    context.update({
        "low_stock_items": low_stock_items[:6],
        "low_stock_total": len(low_stock_items),
        "outstanding_invoices": outstanding_invoices,
        "outstanding_total": len(open_rows),
        "expiring_batches": expiring_batches,
    })
    return context
