from django.contrib.admin.apps import AdminConfig


class OmniLedgerAdminConfig(AdminConfig):
    """Swap Django's default admin site for one that checks the Admin group."""

    default_site = 'core.admin.OmniLedgerAdminSite'
