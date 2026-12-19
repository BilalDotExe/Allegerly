from django import template
from django.core.paginator import Paginator

register = template.Library()


@register.filter
def page_window(page_obj):
    """Page numbers to show around the current page, e.g. 1 … 14 15 16 … 30.

    Long lists (the audit log has hundreds of entries) used to print one button
    per page, which ran off the screen. Gaps come back as Paginator.ELLIPSIS.
    """
    return page_obj.paginator.get_elided_page_range(page_obj.number, on_each_side=1, on_ends=1)


@register.filter
def is_gap(value):
    return value == Paginator.ELLIPSIS
