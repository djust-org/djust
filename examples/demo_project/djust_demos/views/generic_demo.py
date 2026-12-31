"""Demo showcase for djust.generic power-ups (#4522).

Demonstrates ``LiveListView`` with declarative bulk actions, inline row editing,
URL-synced drawer create/update, and ``live_queries = True`` on ``Product``.
"""

from __future__ import annotations

from demo_app.models import Product
from djust.generic import LiveListView, bulk_action


class GenericProductListView(LiveListView):
    """Interactive CRUD showcase powered by ``djust.generic.LiveListView``."""

    title = "Products (djust.generic Showcase)"
    model = Product
    live_queries = True
    list_display = ["name", "category", "price", "stock", "is_active"]
    search_fields = ["name", "category"]
    filter_fields = ["is_active"]
    ordering = ["name"]
    paginate_by = 15

    # Declarative bulk actions
    actions = ["activate_selected", "deactivate_selected"]

    # Inline row editing for quick inventory updates
    list_editable = ["price", "stock", "is_active"]

    # URL-synced right-side drawer for creating and editing products
    modal_fields = ["name", "category", "price", "stock", "is_active"]
    modal_mode = "drawer"

    @bulk_action(label="Activate selected")
    def activate_selected(self, queryset):
        updated = queryset.update(is_active=True)
        return "Activated %d product(s)." % updated

    @bulk_action(label="Deactivate selected", confirm="Deactivate selected products?")
    def deactivate_selected(self, queryset):
        updated = queryset.update(is_active=False)
        return "Deactivated %d product(s)." % updated
