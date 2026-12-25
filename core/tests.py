from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import Client, TestCase
from django.urls import reverse

from core.money import money, zero_money
from core.permissions import (
    GROUP_ADMIN,
    GROUP_EMPLOYEE,
    GROUP_STAFF,
    GROUP_VIEW_ONLY,
    can_view,
    is_admin,
    is_employee,
    is_staff_user,
)
from core.utils import generate_temp_password


class MoneyHelperTests(TestCase):
    def test_rounds_half_up_to_two_places(self):
        self.assertEqual(money('1.005'), Decimal('1.01'))
        self.assertEqual(money(Decimal('1.004')), Decimal('1.00'))

    def test_zero_money(self):
        self.assertEqual(zero_money(), Decimal('0.00'))


class PermissionGroupMigrationTests(TestCase):
    def test_three_groups_exist(self):
        names = set(Group.objects.values_list('name', flat=True))
        self.assertTrue({GROUP_ADMIN, GROUP_STAFF, GROUP_VIEW_ONLY}.issubset(names))


class PermissionHelperTests(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_user('admin_u', password='test-pass-123')
        self.staff_user = User.objects.create_user('staff_u', password='test-pass-123')
        self.view_user = User.objects.create_user('view_u', password='test-pass-123')
        self.nobody = User.objects.create_user('nobody', password='test-pass-123')

        self.admin_user.groups.add(Group.objects.get(name=GROUP_ADMIN))
        self.staff_user.groups.add(Group.objects.get(name=GROUP_STAFF))
        self.view_user.groups.add(Group.objects.get(name=GROUP_VIEW_ONLY))

    def test_admin_flags(self):
        self.assertTrue(is_admin(self.admin_user))
        self.assertFalse(is_admin(self.staff_user))

    def test_staff_flags(self):
        self.assertTrue(is_staff_user(self.admin_user))
        self.assertTrue(is_staff_user(self.staff_user))
        self.assertFalse(is_staff_user(self.view_user))

    def test_can_view(self):
        self.assertTrue(can_view(self.view_user))
        self.assertFalse(can_view(self.nobody))


class AuthViewTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user('worker', password='test-pass-123')
        self.user.groups.add(Group.objects.get(name=GROUP_STAFF))

    def test_dashboard_requires_login(self):
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_dashboard_forbidden_without_group(self):
        lone = User.objects.create_user('lone', password='test-pass-123')
        # force_login bypasses AxesStandaloneBackend, which needs a real request
        self.client.force_login(lone)
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 403)

    def test_dashboard_ok_for_grouped_user(self):
        # force_login bypasses AxesStandaloneBackend, which needs a real request
        self.client.force_login(self.user)
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)

    def test_login_page_loads(self):
        response = self.client.get(reverse('login'))
        self.assertEqual(response.status_code, 200)


class AdminSitePermissionTests(TestCase):
    """Django admin must use the Admin group, not is_staff."""

    def setUp(self):
        self.client = Client()
        password = 'test-pass-123'

        self.admin_user = User.objects.create_user('admin_u', password=password)
        self.admin_user.groups.add(Group.objects.get(name=GROUP_ADMIN))

        # is_staff=True on Staff must still be denied — that was the old gate.
        self.staff_user = User.objects.create_user(
            'staff_u', password=password, is_staff=True
        )
        self.staff_user.groups.add(Group.objects.get(name=GROUP_STAFF))

        self.view_user = User.objects.create_user('view_u', password=password)
        self.view_user.groups.add(Group.objects.get(name=GROUP_VIEW_ONLY))

    def test_anonymous_is_sent_to_admin_login(self):
        response = self.client.get(reverse('admin:index'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('admin:login'), response.url)

    def test_staff_forbidden_even_if_is_staff(self):
        self.client.force_login(self.staff_user)
        response = self.client.get(reverse('admin:index'))
        self.assertEqual(response.status_code, 403)

    def test_view_only_forbidden(self):
        self.client.force_login(self.view_user)
        response = self.client.get(reverse('admin:index'))
        self.assertEqual(response.status_code, 403)

    def test_admin_group_allowed_without_is_staff(self):
        self.assertFalse(self.admin_user.is_staff)
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse('admin:index'))
        self.assertEqual(response.status_code, 200)


def _admin_group_user(username):
    # Not a superuser: the superuser owner gets the Home page at "/", while
    # everyone else still gets the dashboard these tests check.
    user = User.objects.create_user(username, password='pw12345!x')
    user.groups.add(Group.objects.get(name=GROUP_ADMIN))
    return user


class DashboardChartTests(TestCase):
    def setUp(self):
        self.user = _admin_group_user('chartuser')
        self.client = Client()
        self.client.force_login(self.user)

    def test_dashboard_renders_with_empty_database(self):
        for value in ('', '3', '12', 'junk'):
            response = self.client.get(reverse('dashboard'), {'range': value})
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'All caught up')

    def test_dashboard_reflects_issued_invoice_and_payment(self):
        from datetime import timedelta
        from django.utils import timezone
        from customers.models import Customer
        from inventory.models import Item
        from invoices.models import Invoice, InvoiceLine, Payment
        from core.dashboard_data import build_dashboard

        customer = Customer.objects.create(first_name='Acme')
        item = Item.objects.create(sku='S1', name='Soap', cost_price=Decimal('2'), sale_price=Decimal('5'))
        today = timezone.localdate()
        invoice = Invoice.objects.create(customer=customer, created_by=self.user)
        InvoiceLine.objects.create(invoice=invoice, item=item, quantity=10, unit_price=Decimal('5.00'))
        invoice.status = 'issued'
        invoice.issue_date = today - timedelta(days=45)
        invoice.due_date = today - timedelta(days=40)
        invoice.save()
        Payment.objects.create(invoice=invoice, amount=Decimal('20.00'), method='cash',
                               payment_date=today, created_by=self.user)

        data = build_dashboard(6, today)
        kpis = {k['label']: k for k in data['kpis']}
        self.assertEqual(kpis['Outstanding']['value'], '$30.00')
        self.assertEqual(kpis['Outstanding']['flag'], '$30.00 overdue')
        self.assertEqual(kpis['Cash received']['value'], '$20.00')
        # One ageing bucket says nothing the table doesn't, so the bars are left out.
        self.assertEqual(data['ageing_bars'], [])
        self.assertEqual(data['top_customers'][0]['label'], 'Acme')
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse('invoices:payment', args=[invoice.pk]))

    def test_cash_flow_ignores_payments_on_voided_invoices(self):
        from django.utils import timezone
        from customers.models import Customer
        from inventory.models import Item
        from invoices.models import Invoice, InvoiceLine, Payment
        from core.dashboard_data import build_dashboard

        customer = Customer.objects.create(first_name='Acme')
        item = Item.objects.create(sku='S1', name='Soap', cost_price=Decimal('2'), sale_price=Decimal('5'))
        today = timezone.localdate()
        invoice = Invoice.objects.create(customer=customer, created_by=self.user)
        InvoiceLine.objects.create(invoice=invoice, item=item, quantity=10, unit_price=Decimal('5.00'))
        invoice.status = 'issued'
        invoice.issue_date = invoice.due_date = today
        invoice.save()
        Payment.objects.create(invoice=invoice, amount=Decimal('20.00'), method='cash',
                               payment_date=today, created_by=self.user)
        Invoice.objects.filter(pk=invoice.pk).update(status='voided')

        cash = next(k for k in build_dashboard(6, today)['kpis'] if k['label'] == 'Cash received')
        self.assertEqual(cash['value'], '$0.00')

    def test_returns_count_as_losses_at_cost(self):
        from django.utils import timezone
        from customers.models import Customer
        from inventory.models import Item
        from invoices.models import Invoice, InvoiceLine
        from returns.models import ReturnRecord
        from core.dashboard_data import build_dashboard

        customer = Customer.objects.create(first_name='Acme')
        item = Item.objects.create(sku='S1', name='Soap', cost_price=Decimal('2'), sale_price=Decimal('5'))
        today = timezone.localdate()
        invoice = Invoice.objects.create(customer=customer, created_by=self.user)
        line = InvoiceLine.objects.create(invoice=invoice, item=item, quantity=10, unit_price=Decimal('5.00'))
        ReturnRecord.objects.create(invoice_line=line, quantity=3, date_returned=today,
                                    is_restockable=False, created_by=self.user)
        ReturnRecord.objects.create(invoice_line=line, quantity=4, date_returned=today,
                                    is_restockable=True, created_by=self.user)   # back on the shelf

        loss = next(k for k in build_dashboard(6, today)['kpis'] if k['label'] == 'Stock loss')
        self.assertEqual(loss['value'], '$6.00')   # 3 x $2 cost, not 3 x $5 sale price


class DashboardFixTests(TestCase):
    """Month-to-date comparisons, recently expired batches and bulk-loaded tables."""

    def setUp(self):
        from customers.models import Customer
        from inventory.models import Item
        self.user = _admin_group_user('dashfix')
        self.client = Client()
        self.client.force_login(self.user)
        self.customer = Customer.objects.create(first_name='Acme')
        self.item = Item.objects.create(sku='S1', name='Soap', cost_price=Decimal('2'),
                                        sale_price=Decimal('5'), reorder_level=10)

    def _issued_invoice(self, issue_date, qty=1, due_date=None):
        from invoices.models import Invoice, InvoiceLine
        invoice = Invoice.objects.create(customer=self.customer, created_by=self.user)
        InvoiceLine.objects.create(invoice=invoice, item=self.item, quantity=qty, unit_price=Decimal('5.00'))
        invoice.status = 'issued'
        invoice.issue_date = issue_date
        invoice.due_date = due_date or issue_date
        invoice.save()
        return invoice

    def test_revenue_compares_with_same_point_last_month(self):
        from datetime import date
        from core.dashboard_data import build_dashboard
        today = date(2026, 10, 18)
        self._issued_invoice(date(2026, 10, 5), qty=2)    # $10 this month
        self._issued_invoice(date(2026, 9, 10), qty=2)    # $10 by Sep 18 -> counts
        self._issued_invoice(date(2026, 9, 25), qty=20)   # $100 after Sep 18 -> ignored
        revenue = next(k for k in build_dashboard(6, today)['kpis'] if k['label'] == 'Revenue')
        self.assertEqual(revenue['value'], '$10.00')
        self.assertTrue(revenue['delta']['flat'])
        self.assertIn('$10.00', revenue['foot'])

    def test_same_point_clamps_to_end_of_short_month(self):
        from datetime import date
        from core.dashboard_data import _same_point_last_month
        self.assertEqual(_same_point_last_month(date(2026, 3, 31)), (date(2026, 2, 1), date(2026, 2, 28)))
        self.assertEqual(_same_point_last_month(date(2026, 1, 15)), (date(2025, 12, 1), date(2025, 12, 15)))

    def test_recently_expired_batch_still_shown(self):
        from datetime import timedelta
        from django.utils import timezone
        from production.models import ProductionBatch
        today = timezone.localdate()
        for code, offset in (('OLD', -45), ('GONE', -3), ('SOON', 5)):
            ProductionBatch.objects.create(
                batch_code=code, item=self.item, quantity_produced=12, created_by=self.user,
                production_date=today - timedelta(days=60), expiry_date=today + timedelta(days=offset),
            )
        response = self.client.get(reverse('dashboard'))
        self.assertContains(response, 'Expired 3 days ago')
        self.assertContains(response, '5 days left')
        self.assertNotContains(response, 'OLD')

    def test_tables_use_bulk_figures_with_bounded_queries(self):
        from datetime import timedelta
        from django.utils import timezone
        from inventory.models import Item
        today = timezone.localdate()
        for i in range(8):
            Item.objects.create(sku=f'L{i}', name=f'Low {i}', cost_price=Decimal('1'),
                                sale_price=Decimal('2'), reorder_level=5)
            self._issued_invoice(today - timedelta(days=40 - i), due_date=today - timedelta(days=30 - i))
        self.client.get(reverse('dashboard'))  # warm session/business lookups
        # 22 + one for expense lines (KPI, cash flow, expense chart), + 4 because an
        # Admin-group user (unlike a superuser) is checked for groups and permissions.
        with self.assertNumQueries(27):
            response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.context['outstanding_total'], 8)
        self.assertEqual(response.context['low_stock_total'], 9)
        first = response.context['outstanding_invoices'][0]
        self.assertEqual(first.balance, Decimal('5.00'))
        self.assertEqual(first.days_overdue, 30)


class OwnerHomeTests(TestCase):
    """The superuser owner lands on Home; the dashboard moves to /analytics/ for them."""

    def setUp(self):
        from customers.models import Customer
        from inventory.models import Item
        self.owner = User.objects.create_superuser('home_owner', password='pw12345!x')
        self.admin_user = _admin_group_user('home_admin')
        self.staff_user = User.objects.create_user('home_staff', password='pw12345!x')
        self.staff_user.groups.add(Group.objects.get(name=GROUP_STAFF))
        self.employee = User.objects.create_user('home_emp', password='pw12345!x')
        self.employee.groups.add(Group.objects.get(name=GROUP_EMPLOYEE))
        self.customer = Customer.objects.create(first_name='Acme')
        self.item = Item.objects.create(sku='S1', name='Soap', cost_price=Decimal('2'),
                                        sale_price=Decimal('5'), reorder_level=10)

    def _get(self, user, name):
        self.client.force_login(user)
        return self.client.get(reverse(name))

    def test_owner_gets_home_page(self):
        response = self._get(self.owner, 'dashboard')
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'core/home.html')
        self.assertTemplateNotUsed(response, 'core/dashboard.html')
        self.assertContains(response, '<h1>Home</h1>', html=True)
        self.assertContains(response, 'Quick actions')
        self.assertContains(response, reverse('invoices:create'))
        self.assertContains(response, reverse("ledger:journal"))        # Journal tiles are live
        self.assertContains(response, reverse("ledger:entry_create"))
        self.assertContains(response, reverse('analytics'))

    def test_admin_and_staff_keep_dashboard_with_attention(self):
        for user in (self.admin_user, self.staff_user):
            response = self._get(user, 'dashboard')
            self.assertEqual(response.status_code, 200)
            self.assertTemplateUsed(response, 'core/dashboard.html')
            self.assertContains(response, 'Needs attention')

    def test_employee_dashboard_unchanged(self):
        response = self._get(self.employee, 'dashboard')
        self.assertTemplateUsed(response, 'core/dashboard_employee.html')

    def test_analytics_for_owner_only_and_without_attention(self):
        response = self._get(self.owner, 'analytics')
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'core/dashboard.html')
        self.assertNotContains(response, 'Needs attention')
        self.assertContains(response, '<h1>Analytics</h1>', html=True)
        self.assertContains(response, 'href="?range=3"')
        self.assertEqual(self.client.get(reverse('analytics'), {'range': '12'}).status_code, 200)
        for user in (self.admin_user, self.staff_user, self.employee):
            self.assertEqual(self._get(user, 'analytics').status_code, 403)

    def test_nav_shows_home_and_analytics_for_owner_only(self):
        response = self._get(self.owner, 'dashboard')
        self.assertContains(response, '>Home</span></a>')
        self.assertContains(response, '>Analytics</span></a>')
        self.assertNotContains(response, '>Dashboard</span></a>')
        response = self._get(self.admin_user, 'dashboard')
        self.assertContains(response, '>Dashboard</span></a>')
        self.assertNotContains(response, '>Home</span></a>')
        self.assertNotContains(response, '>Analytics</span></a>')

    def test_breadcrumbs(self):
        self.assertEqual(self._get(self.owner, 'dashboard').context['breadcrumbs'][0]['label'], 'Home')
        self.assertEqual(self._get(self.owner, 'analytics').context['breadcrumbs'],
                         [{'label': 'Home', 'href': reverse('dashboard')}, {'label': 'Analytics', 'href': None}])
        # Even a single crumb is rendered in the sidebar.
        self.assertContains(self._get(self.owner, 'dashboard'), '<span aria-current="page">Home</span>')
        self.assertEqual(self._get(self.admin_user, 'dashboard').context['breadcrumbs'][0]['label'], 'Dashboard')

    def test_home_all_caught_up_when_nothing_to_do(self):
        from inventory.models import StockMovement
        StockMovement.objects.create(item=self.item, quantity=50, movement_type='adjustment',
                                     created_by=self.owner)
        response = self._get(self.owner, 'dashboard')
        self.assertEqual(response.context['attention_rows'], [])
        self.assertContains(response, 'All caught up')

    def test_home_attention_rows(self):
        from datetime import timedelta
        from django.utils import timezone
        from invoices.models import CreditNote, Invoice, InvoiceLine
        from production.models import ProductionBatch
        from purchasing.models import PurchaseOrder, PurchaseOrderLine
        from vendors.models import Vendor
        from core.home_data import build_attention
        today = timezone.localdate()

        overdue = Invoice.objects.create(customer=self.customer, created_by=self.owner)
        InvoiceLine.objects.create(invoice=overdue, item=self.item, quantity=8, unit_price=Decimal('5.00'))
        overdue.status = 'issued'
        overdue.issue_date = today - timedelta(days=40)
        overdue.due_date = today - timedelta(days=10)
        overdue.save()
        Invoice.objects.create(customer=self.customer, created_by=self.owner)   # a draft
        ProductionBatch.objects.create(batch_code='B1', item=self.item, quantity_produced=5,
                                       created_by=self.owner, production_date=today - timedelta(days=90),
                                       expiry_date=today + timedelta(days=3))
        vendor = Vendor.objects.create(name='Oils Co')
        po = PurchaseOrder.objects.create(vendor=vendor, order_date=today, created_by=self.owner)
        PurchaseOrderLine.objects.create(purchase_order=po, item_name='Lye', quantity=4, unit_cost=Decimal('2.50'))
        po.status = 'ordered'
        po.save()
        CreditNote.objects.create(customer=self.customer, invoice=overdue, amount=Decimal('7.00'),
                                  created_by=self.owner)

        rows = {row['href']: row for row in build_attention(today)}
        self.assertEqual(rows[reverse('vendors:list')]['detail'], '$10.00')
        self.assertEqual(rows[reverse('invoices:credit_list')]['detail'], '$7.00')
        self.assertIn('1 purchase order', rows[reverse('purchasing:list')]['label'])
        self.assertIn('1 batch', rows[reverse('production:list')]['label'])
        self.assertIn('1 item', rows[reverse('inventory:list')]['label'])   # no stock at all
        labels = [row['label'] for row in build_attention(today)]
        self.assertIn('1 overdue invoice', labels)
        self.assertIn('1 draft invoice not issued', labels)

        self.client.force_login(self.owner)
        with self.assertNumQueries(24):   # 21 + money tiles (2) + opening-balance check (1)
            response = self.client.get(reverse('dashboard'))
        self.assertContains(response, '1 overdue invoice')
        self.assertContains(response, '$40.00')


class ChartHelperTests(TestCase):
    def test_nice_max_and_empty_sparkline(self):
        from core.charts import nice_max, sparkline, delta
        self.assertEqual(nice_max(0), 1.0)
        self.assertEqual(nice_max(730), 1000)
        self.assertIsNone(sparkline([0, 0, 0]))
        self.assertIsNone(delta(5, 0))


from core.utils import format_us_phone


class UsPhoneFormatTests(TestCase):
    def test_ten_digits(self):
        self.assertEqual(format_us_phone("2132915566"), "(213) 291-5566")

    def test_formatted_input_reformats_cleanly(self):
        self.assertEqual(format_us_phone("(213) 291-5566"), "(213) 291-5566")
        self.assertEqual(format_us_phone("213-291-5566"), "(213) 291-5566")

    def test_leading_country_code_dropped(self):
        self.assertEqual(format_us_phone("12132915566"), "(213) 291-5566")
        self.assertEqual(format_us_phone("+1 213 291 5566"), "(213) 291-5566")

    def test_non_us_length_passed_through_unchanged(self):
        self.assertEqual(format_us_phone("12345"), "12345")
        self.assertEqual(format_us_phone("2132915566 ext 2"), "2132915566 ext 2")

    def test_blank_passed_through(self):
        self.assertEqual(format_us_phone(""), "")
        self.assertIsNone(format_us_phone(None))


class GenerateTempPasswordTests(TestCase):
    def test_eight_chars_mixed_case_and_digit(self):
        password = generate_temp_password()
        self.assertEqual(len(password), 8)
        self.assertTrue(any(c.isupper() for c in password))
        self.assertTrue(any(c.islower() for c in password))
        self.assertTrue(any(c.isdigit() for c in password))
        self.assertFalse(password.isdigit())  # NumericPasswordValidator would reject this

    def test_custom_length(self):
        self.assertEqual(len(generate_temp_password(12)), 12)

    def test_passwords_are_not_repeated(self):
        passwords = {generate_temp_password() for _ in range(25)}
        self.assertGreater(len(passwords), 20)


class EmployeeGroupTests(TestCase):
    def test_employee_group_exists(self):
        self.assertTrue(Group.objects.filter(name=GROUP_EMPLOYEE).exists())


class IsEmployeeHelperTests(TestCase):
    def setUp(self):
        self.employee = User.objects.create_user('helper_emp', password='test-pass-123')
        self.employee.groups.add(Group.objects.get(name=GROUP_EMPLOYEE))
        self.superuser = User.objects.create_superuser('helper_super', password='test-pass-123')
        self.admin_user = User.objects.create_user('helper_admin', password='test-pass-123')
        self.admin_user.groups.add(Group.objects.get(name=GROUP_ADMIN))

    def test_employee_group_member_is_employee(self):
        self.assertTrue(is_employee(self.employee))

    def test_superuser_is_never_employee(self):
        # Must stay False: this flag swaps in the trimmed dashboard/sidebar,
        # and the account owner's own superuser login must never see those.
        self.assertFalse(is_employee(self.superuser))

    def test_other_groups_are_not_employee(self):
        self.assertFalse(is_employee(self.admin_user))

    def test_anonymous_is_not_employee(self):
        from django.contrib.auth.models import AnonymousUser
        self.assertFalse(is_employee(AnonymousUser()))


class EmployeeAccessRestrictionTests(TestCase):
    """Employee accounts: invoices/purchasing/returns/damages yes, everything else no."""

    def setUp(self):
        self.client = Client()
        self.employee = User.objects.create_user('restricted_emp', password='test-pass-123')
        self.employee.groups.add(Group.objects.get(name=GROUP_EMPLOYEE))
        self.client.force_login(self.employee)

    def test_allowed_areas(self):
        for name in (
            'invoices:list', 'invoices:create', 'purchasing:list', 'purchasing:create',
            'returns:list', 'returns:create', 'damages:list', 'damages:create',
            'invoices:credit_list',
        ):
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 200, f'{name} should be reachable by Employee')

    def test_restricted_areas(self):
        for name in (
            'customers:list', 'customers:create', 'vendors:list', 'vendors:create',
            'inventory:list', 'inventory:create', 'inventory:movements',
            'inventory:expiry_list', 'production:list', 'production:create',
            'reports:index', 'reports:sales',
        ):
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 403, f'{name} should be forbidden for Employee')

    def test_employee_dashboard_is_trimmed(self):
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'core/dashboard_employee.html')
        self.assertContains(response, 'Quick links')

    def test_sidebar_hides_restricted_links(self):
        response = self.client.get(reverse('dashboard'))
        # Nav labels sit in <span class="side-label">, so match the full label span.
        self.assertNotContains(response, '>Customers</span></a>')
        self.assertNotContains(response, '>Items</span></a>')
        # ">Reports<" (not just "Reports<") so this doesn't false-match
        # the still-allowed "Damage Reports" link, which also ends in "Reports".
        self.assertNotContains(response, '>Reports</span></a>')
        self.assertContains(response, '>Invoices</span></a>')
        self.assertContains(response, '>Purchase Orders</span></a>')
        self.assertContains(response, '>Returns</span></a>')
        self.assertContains(response, '>Damage Reports</span></a>')

    def test_cannot_reach_employee_management(self):
        self.assertEqual(self.client.get(reverse('employee_list')).status_code, 403)

    def test_cannot_reach_company_settings(self):
        self.assertEqual(self.client.get(reverse('account_settings')).status_code, 403)


class EmployeeManagementViewTests(TestCase):
    """Creating/deleting employees and resetting passwords is superuser-only —
    Admin-group membership alone is not enough."""

    def setUp(self):
        self.client = Client()
        self.superuser = User.objects.create_superuser('mgmt_boss', password='test-pass-123')
        self.admin_user = User.objects.create_user('mgmt_admin', password='test-pass-123')
        self.admin_user.groups.add(Group.objects.get(name=GROUP_ADMIN))

    def test_admin_group_cannot_manage_employees(self):
        self.client.force_login(self.admin_user)
        self.assertEqual(self.client.get(reverse('employee_list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('employee_create')).status_code, 403)

    def test_superuser_can_create_employee_with_manual_password(self):
        self.client.force_login(self.superuser)
        response = self.client.post(reverse('employee_create'), {
            'username': 'newhire', 'first_name': 'New', 'last_name': 'Hire',
            'password': 'Sup3rSecret!42',
        })
        self.assertRedirects(response, reverse('employee_list'))
        employee = User.objects.get(username='newhire')
        self.assertTrue(employee.groups.filter(name=GROUP_EMPLOYEE).exists())
        self.assertTrue(employee.check_password('Sup3rSecret!42'))
        self.assertFalse(employee.is_superuser)
        self.assertFalse(employee.is_staff)

    def test_blank_password_autogenerates_eight_chars(self):
        self.client.force_login(self.superuser)
        self.client.post(reverse('employee_create'), {
            'username': 'autogen', 'first_name': '', 'last_name': '', 'password': '',
        })
        employee = User.objects.get(username='autogen')
        revealed = self.client.session['reveal_password']
        self.assertEqual(revealed['user_id'], employee.pk)
        self.assertEqual(len(revealed['password']), 8)
        self.assertTrue(employee.check_password(revealed['password']))

    def test_password_is_shown_once_then_cleared(self):
        self.client.force_login(self.superuser)
        self.client.post(reverse('employee_create'), {
            'username': 'onceonly', 'first_name': '', 'last_name': '', 'password': '',
        })
        first_view = self.client.get(reverse('employee_list'))
        self.assertContains(first_view, 'Password for onceonly')
        second_view = self.client.get(reverse('employee_list'))
        self.assertNotContains(second_view, 'Password for onceonly')

    def test_duplicate_username_rejected(self):
        self.client.force_login(self.superuser)
        User.objects.create_user('taken', password='test-pass-123')
        response = self.client.post(reverse('employee_create'), {
            'username': 'taken', 'first_name': '', 'last_name': '', 'password': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(username='taken', groups__name=GROUP_EMPLOYEE).exists())

    def test_weak_password_rejected(self):
        self.client.force_login(self.superuser)
        response = self.client.post(reverse('employee_create'), {
            'username': 'weakpw', 'first_name': '', 'last_name': '', 'password': '1234567',
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(username='weakpw').exists())

    def test_reset_password(self):
        self.client.force_login(self.superuser)
        employee = User.objects.create_user('resetme', password='old-pass-123')
        employee.groups.add(Group.objects.get(name=GROUP_EMPLOYEE))
        self.client.post(reverse('employee_reset_password', args=[employee.pk]), {'password': 'Br4ndNewPass!'})
        employee.refresh_from_db()
        self.assertTrue(employee.check_password('Br4ndNewPass!'))

    def test_toggle_active(self):
        self.client.force_login(self.superuser)
        employee = User.objects.create_user('togglee', password='test-pass-123')
        employee.groups.add(Group.objects.get(name=GROUP_EMPLOYEE))
        self.assertTrue(employee.is_active)
        self.client.post(reverse('employee_toggle_active', args=[employee.pk]))
        employee.refresh_from_db()
        self.assertFalse(employee.is_active)
        self.client.post(reverse('employee_toggle_active', args=[employee.pk]))
        employee.refresh_from_db()
        self.assertTrue(employee.is_active)

    def test_delete_employee_with_no_history(self):
        self.client.force_login(self.superuser)
        employee = User.objects.create_user('deleteme', password='test-pass-123')
        employee.groups.add(Group.objects.get(name=GROUP_EMPLOYEE))
        self.client.post(reverse('employee_delete', args=[employee.pk]))
        self.assertFalse(User.objects.filter(pk=employee.pk).exists())

    def test_superuser_in_employee_group_is_never_listed_or_manageable(self):
        # A superuser could end up with the Employee group too (e.g. picked up
        # via /admin/, or a test fixture that adds every group). They must
        # never appear in this list, or a misclick could deactivate/delete
        # the account the admin is currently logged in as.
        self.superuser.groups.add(Group.objects.get(name=GROUP_EMPLOYEE))
        self.client.force_login(self.superuser)

        listing = self.client.get(reverse('employee_list'))
        # The username legitimately appears in the topbar (who's logged in) —
        # what matters is the table itself, which must list no one.
        self.assertContains(listing, 'No employee accounts yet')

        for name, kwargs in (
            ('employee_reset_password', {}), ('employee_toggle_active', {}), ('employee_delete', {}),
        ):
            response = self.client.post(reverse(name, args=[self.superuser.pk]), kwargs)
            self.assertEqual(response.status_code, 404, f'{name} must not operate on a superuser')

        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.is_active)
        self.assertTrue(User.objects.filter(pk=self.superuser.pk).exists())

    def test_delete_employee_with_history_is_protected(self):
        from customers.models import Customer
        from invoices.models import Invoice

        self.client.force_login(self.superuser)
        employee = User.objects.create_user('busyemployee', password='test-pass-123')
        employee.groups.add(Group.objects.get(name=GROUP_EMPLOYEE))
        customer = Customer.objects.create(first_name='Record')
        Invoice.objects.create(customer=customer, created_by=employee)

        response = self.client.post(reverse('employee_delete', args=[employee.pk]), follow=True)
        self.assertTrue(User.objects.filter(pk=employee.pk).exists())
        shown = [str(m) for m in response.context['messages']]
        self.assertTrue(any('deactivate' in m.lower() for m in shown))
