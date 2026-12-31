"""
Draft Mode functionality for djust LiveView.

Provides automatic draft saving to localStorage for forms and editors.
"""

from typing import Any, Optional

from djust._internal.exposure.core import ProviderContract
from djust._internal.exposure.providers import provide_context

#: ADR-038 E2-1: the draft configuration keys, render-only.
DRAFTS_PROVIDER = ProviderContract(
    "djust.drafts", rendered=frozenset({"draft_enabled", "draft_key", "draft_clear"})
)


class DraftModeMixin:
    """
    Mixin for LiveView classes to enable automatic draft saving to localStorage.

    Usage:
        class ArticleEditorView(DraftModeMixin, LiveView):
            template_name = 'article_editor.html'
            draft_enabled = True  # Enable draft mode (default: True)
            draft_key = 'article_editor'  # Custom draft key (optional)

            def mount(self, request, article_id=None):
                self.article_id = article_id
                # Draft will auto-restore on page load

            def save_article(self, title: str, content: str):
                # Save article to database
                article = Article.objects.create(title=title, content=content)
                # Clear draft on successful save
                self.clear_draft()
                return {'success': True}

    Features:
        - Auto-save every 500ms (debounced)
        - Auto-restore on page load
        - Clear draft on successful form submit
        - Works with any form fields or contenteditable elements

    Client-side JavaScript:
        - Monitors all input/textarea/contenteditable elements
        - Saves to localStorage automatically
        - Restores on page load
        - Can be controlled via data-draft-* attributes
    """

    # Override these in your view class
    draft_enabled: bool = True
    draft_key: Optional[str] = None
    _djust_context_providers = (DRAFTS_PROVIDER,)

    def get_draft_key(self) -> str:
        """
        Get the draft key for localStorage.

        Override this method to customize the draft key based on view state.

        Returns:
            Draft key string (e.g., 'article_editor_42')
        """
        if self.draft_key:
            return self.draft_key

        # Default: Use view class name
        return f"{self.__class__.__name__.lower()}_draft"

    def clear_draft(self) -> None:
        """
        Clear the draft from localStorage.

        Call this method after successful form submission or when the draft
        should be discarded (e.g., user explicitly deletes it).

        This sets a flag that the next render puts on the draft root
        (``data-draft-clear``); the client clears localStorage when it applies
        that render, whether it arrives as a page load or as a patch.
        """
        # Set a flag in the response that client-side JS will read. Always
        # (re-)arm it: get_context_data resets it to False after a render, so a
        # hasattr() guard ignored every clear_draft() after the first (#2971).
        self._draft_clear_requested = True
        # Over a live connection, also tell the open page directly. The
        # attribute alone can't be relied on there: when the previous render
        # already carried it, the next one produces no patch for it (#2971).
        push = getattr(self, "push_event", None)
        if callable(push):
            push("djust:draft-clear", {"key": self.get_draft_key()})

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """
        Add draft configuration to template context.

        This is called automatically by LiveView. Override to customize context.
        """
        # Mixin: ``get_context_data`` is provided by the LiveView it's combined
        # with; guarded by ``hasattr`` so the bare-mixin MRO stays safe.
        context = (
            super().get_context_data(**kwargs)  # type: ignore[misc]
            if hasattr(super(), "get_context_data")
            else {}
        )

        # Add draft configuration
        provide_context(self, context, DRAFTS_PROVIDER.name, "draft_enabled", self.draft_enabled)
        provide_context(self, context, DRAFTS_PROVIDER.name, "draft_key", self.get_draft_key())

        # Add clear flag if requested
        if hasattr(self, "_draft_clear_requested") and self._draft_clear_requested:
            provide_context(self, context, DRAFTS_PROVIDER.name, "draft_clear", True)
            self._draft_clear_requested = False  # Reset flag

        return context
