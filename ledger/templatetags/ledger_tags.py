from django import template

from ledger.reports import entries_for_document

register = template.Library()


@register.inclusion_tag("ledger/_journal_panel.html", takes_context=True)
def journal_panel(context, document):
    """The owner-only "In the journal" panel on a document page (invoice, PO, expense...)."""
    request = context.get("request")
    if request is None or not request.user.is_superuser:
        return {"show": False}
    entries = list(entries_for_document(document))
    return {"show": True, "entries": entries}
