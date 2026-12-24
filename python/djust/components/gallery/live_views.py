"""LiveView-based gallery views for interactive component browsing.

Uses descriptor-based components (DEP-002) for interactive state management.
Theme is handled at the site level via the gallery_theme context processor —
views don't need to know about theming.
"""

from typing import TYPE_CHECKING, Any, Dict, Optional

from django.http import Http404

from djust import LiveView
from djust.components.base import BoundComponent
from djust.decorators import event_handler

from djust.components.descriptors import (
    Accordion,
    Collapsible,
    Modal,
    Sheet,
    Tabs,
)

from .access import GalleryAccessMixin
from .views import _render_component_cards

# This mixin is only ever combined with LiveView (see the class declarations
# below). Declaring LiveView as the type-time base lets the strict checker
# resolve the inherited LiveView surface (`super().get_context_data()`,
# attribute access) without changing the runtime MRO — at runtime the base is
# the bare ``object``, exactly as before.
if TYPE_CHECKING:
    _GalleryMixinBase = LiveView
else:
    _GalleryMixinBase = object


# ---------------------------------------------------------------------------
# Base
# ---------------------------------------------------------------------------


def _category_url(slug: str) -> str:
    """The LiveView URL for a category — reversed, not spelled out.

    The templates used `href="/lv/{{ slug }}/"`, an absolute path that assumes
    the gallery is mounted at the site root. The theming app mounts it at
    `/theme/components/`, where every one of those links 404'd — including the
    ones the search results use, so searching the gallery and clicking a result
    was a dead end. `href="lv/…"` is not a fix either: resolved from
    `/theme/components/form/` it becomes `/theme/components/form/lv/…`.

    Reversed, so it is correct under any mount point. Tries the bare name first
    (a project including the gallery's urls directly) and then the theming
    namespace (djust.theming.urls, which is where this gallery is mounted in
    djust's own stack).
    """
    from django.urls import NoReverseMatch, reverse

    for name in (f"gallery-{slug}-lv", f"djust_theming:gallery-{slug}-lv"):
        try:
            # `str()` because `reverse` is untyped: returning its value directly
            # trips mypy's no-any-return on this `-> str` signature (ADR-023).
            return str(reverse(name))
        except NoReverseMatch:
            continue
    return ""


class GalleryCategoryMixin(GalleryAccessMixin, _GalleryMixinBase):
    """Base for per-category gallery views.

    Handles category validation, sidebar data, navigation, and component
    rendering.  Theme is NOT this mixin's concern — it comes from the
    ``gallery_theme`` context processor.

    Subclasses declare their category and interactive components::

        class LayoutGalleryView(GalleryCategoryMixin, LiveView):
            category_slug = "layout"
            accordion = Accordion()
            tabs = Tabs()
    """

    template_name: Optional[str] = "djust_components/gallery/category.html"
    login_required = False
    category_slug = ""

    def mount(self, request: Any, **kwargs: Any) -> None:
        from .examples import CATEGORIES, CATEGORY_ORDER
        from .registry import get_gallery_data

        slug = self.category_slug
        if slug not in CATEGORIES:
            raise Http404(f"Unknown category: {slug}")

        self.category_label = CATEGORIES[slug]

        # Sidebar
        data = get_gallery_data()
        categories = data["categories"]
        self.category_cards = [
            {
                "slug": s,
                "label": CATEGORIES.get(s, s.title()),
                "count": len(categories.get(CATEGORIES.get(s, s.title()), [])),
                "url": _category_url(s),
            }
            for s in CATEGORY_ORDER
        ]

        # Components for this category
        self.raw_components = categories.get(self.category_label, [])
        self.active_category = slug

        # Prev/next navigation
        idx = CATEGORY_ORDER.index(slug)
        self.prev_category = (
            {
                "slug": CATEGORY_ORDER[idx - 1],
                "label": CATEGORIES.get(CATEGORY_ORDER[idx - 1], ""),
                "url": _category_url(CATEGORY_ORDER[idx - 1]),
            }
            if idx > 0
            else None
        )
        self.next_category = (
            {
                "slug": CATEGORY_ORDER[idx + 1],
                "label": CATEGORIES.get(CATEGORY_ORDER[idx + 1], ""),
                "url": _category_url(CATEGORY_ORDER[idx + 1]),
            }
            if idx < len(CATEGORY_ORDER) - 1
            else None
        )

    def get_context_data(self, **kwargs: Any) -> Dict[str, Any]:
        """Re-render component examples with current descriptor state."""
        self.rendered_components = []
        for comp in self.raw_components:
            ctx = self._build_extra_context(comp["name"])
            rendered_html = _render_component_cards([comp], extra_context=ctx)
            self.rendered_components.append(
                {
                    "name": comp["name"],
                    "label": comp["label"],
                    "type": comp["type"],
                    "rendered_html": rendered_html,
                }
            )
        context = super().get_context_data(**kwargs)
        # Explicit exposure: the names the gallery templates read. The
        # declared components (``accordion``, ``tabs``...) render by name.
        # ``raw_components`` is the mixin's working data, not template data.
        context.update(
            category_label=self.category_label,
            category_cards=self.category_cards,
            active_category=self.active_category,
            prev_category=self.prev_category,
            next_category=self.next_category,
            rendered_components=self.rendered_components,
        )
        return context

    def _build_extra_context(self, comp_name: str) -> Dict[str, Any]:
        """Pass descriptor state into template rendering automatically."""
        descriptors = getattr(type(self), "_component_descriptors", {})
        if comp_name not in descriptors:
            return {}
        state = getattr(self, comp_name, None)
        if isinstance(state, BoundComponent):
            state = state.state
        if state is None or not isinstance(state, dict):
            return {}
        return dict(state)


# ---------------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------------


class GalleryIndexView(GalleryAccessMixin, LiveView):
    """Landing page showing category cards with search."""

    exposure_policy = "explicit"
    template_name = "djust_components/gallery/index.html"
    login_required = False

    def mount(self, request: Any, **kwargs: Any) -> None:
        from .examples import CATEGORIES, CATEGORY_ORDER
        from .registry import get_gallery_data

        data = get_gallery_data()
        categories = data["categories"]
        self._category_cards: list[dict[str, Any]] = [
            {
                "slug": s,
                "label": CATEGORIES.get(s, s.title()),
                "count": len(categories.get(CATEGORIES.get(s, s.title()), [])),
                # `_base.html` renders the sidebar from this same list and
                # `index.html` renders the landing grid from it, both via
                # `{{ cat.url }}`. Without the key the attribute resolves to
                # the empty string and every one of the 18 links renders as
                # `href=""` — a link to the current page that looks like a
                # normal link and goes nowhere.
                "url": _category_url(s),
            }
            for s in CATEGORY_ORDER
        ]
        self.category_cards = list(self._category_cards)
        self.total_count = sum(c["count"] for c in self._category_cards)
        self.search_query = ""
        self.filtered_cards: list[dict[str, Any]] = []
        self.filtered_count = 0

        # Flat list of all components for search
        self._all_components = []
        for s in CATEGORY_ORDER:
            label = CATEGORIES.get(s, s.title())
            for comp in categories.get(label, []):
                self._all_components.append(
                    {
                        "name": comp["name"],
                        "label": comp["label"],
                        "category_slug": s,
                        "category_label": label,
                        "url": _category_url(s),
                    }
                )

    def get_context_data(self, **kwargs: Any) -> Dict[str, Any]:
        context = super().get_context_data(**kwargs)
        # Explicit exposure: the names the index template reads.
        context.update(
            category_cards=self.category_cards,
            total_count=self.total_count,
            search_query=self.search_query,
            filtered_cards=self.filtered_cards,
            filtered_count=self.filtered_count,
        )
        return context

    @event_handler
    def search(self, value: str = "", **kwargs: Any) -> None:
        self.search_query = value.strip()
        if not self.search_query:
            self.filtered_cards = []
            self.filtered_count = 0
        else:
            q = self.search_query.lower()
            results = [
                c
                for c in self._all_components
                if q in c["label"].lower()
                or q in c["name"].lower()
                or q in c["category_label"].lower()
            ]
            # Deduplicate by (category_slug, label) — show each unique label once
            seen = set()
            deduped = []
            for c in results:
                key = (c["category_slug"], c["label"])
                if key not in seen:
                    seen.add(key)
                    deduped.append(c)
            self.filtered_cards = deduped
            self.filtered_count = len(deduped)


# ---------------------------------------------------------------------------
# Per-category views
# ---------------------------------------------------------------------------


class LayoutGalleryView(GalleryCategoryMixin, LiveView):
    exposure_policy = "explicit"
    category_slug = "layout"
    accordion = Accordion()
    tabs = Tabs()
    collapsible = Collapsible()
    modal = Modal()
    sheet = Sheet()


class FormGalleryView(GalleryCategoryMixin, LiveView):
    exposure_policy = "explicit"
    category_slug = "form"


class DataGalleryView(GalleryCategoryMixin, LiveView):
    exposure_policy = "explicit"
    category_slug = "data"
    tabs = Tabs()


class OverlayGalleryView(GalleryCategoryMixin, LiveView):
    exposure_policy = "explicit"
    category_slug = "overlay"
    modal = Modal()
    sheet = Sheet()


class FeedbackGalleryView(GalleryCategoryMixin, LiveView):
    exposure_policy = "explicit"
    category_slug = "feedback"


class NavGalleryView(GalleryCategoryMixin, LiveView):
    exposure_policy = "explicit"
    category_slug = "navigation"
    accordion = Accordion()
    tabs = Tabs()


class IndicatorGalleryView(GalleryCategoryMixin, LiveView):
    exposure_policy = "explicit"
    category_slug = "indicator"


class TypographyGalleryView(GalleryCategoryMixin, LiveView):
    exposure_policy = "explicit"
    category_slug = "typography"


class MiscGalleryView(GalleryCategoryMixin, LiveView):
    exposure_policy = "explicit"
    category_slug = "misc"
    accordion = Accordion()
    tabs = Tabs()
    modal = Modal()
