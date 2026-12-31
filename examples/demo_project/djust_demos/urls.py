"""
URL configuration for djust_demos app.
"""

from django.urls import path
from .views import *
from .views.widget_spike import SvelteWidgetSpikeView, VueWidgetSpikeView, WidgetSpikeView
from .views.live_query_demo import LiveQueryDemoView
from .views.local_tabs_demo import LocalTabsDemoView
from .views.optimistic_likes_demo import OptimisticLikesDemoView
from .views.generic_demo import GenericProductListView

app_name = "demos"

urlpatterns = [
    # Demos Index
    path("", DemosIndexView.as_view(), name="index"),
    # Design Proposals
    path("design1/", DemosIndexDesign1View.as_view(), name="design1"),
    path("design2/", DemosIndexDesign2View.as_view(), name="design2"),
    path("design3/", DemosIndexDesign3View.as_view(), name="design3"),
    path("hybrid/", DemosIndexHybridView.as_view(), name="hybrid"),
    path("shadcn/", DemosIndexShadcnView.as_view(), name="shadcn"),
    # Basic Demos
    path("counter/", CounterView.as_view(), name="counter"),
    path("widget-spike/", WidgetSpikeView.as_view(), name="widget-spike"),
    path("widget-spike/vue/", VueWidgetSpikeView.as_view(), name="widget-spike-vue"),
    path("widget-spike/svelte/", SvelteWidgetSpikeView.as_view(), name="widget-spike-svelte"),
    path("local-tabs/", LocalTabsDemoView.as_view(), name="local-tabs"),
    path("optimistic-likes/", OptimisticLikesDemoView.as_view(), name="optimistic-likes"),
    # Live queries: tests/playwright/test_live_query_demo.py.
    path("live-query/", LiveQueryDemoView.as_view(), name="live-query"),
    # djust.generic power-ups showcase (#4522): bulk actions, inline editing, drawer CRUD.
    path("generic/", GenericProductListView.as_view(), name="generic"),
    # Nav Demo (#1742) — dj-navigate cross-view SPA flow dogfood.
    # Two plain LiveViews linked by dj-navigate; the route map auto-derives
    # from these URLconf entries (no live_session wiring needed — #1733).
    path("nav-a/", NavDemoPageAView.as_view(), name="nav-a"),
    path("nav-b/", NavDemoPageBView.as_view(), name="nav-b"),
    # Browser-smoke canary (#1849 / #1848) — mount + inline-in-dj-root script.
    path("browser-smoke/", BrowserSmokeView.as_view(), name="browser-smoke"),
    # ADR-038 E5 live matrix (tests/playwright/test_exposure_matrix.py).
    path("exposure/", ExposureMatrixView.as_view(), name="exposure"),
    # ADR-036 P2 live matrix (tests/playwright/test_strict_parameters.py).
    path("strict-parameters/", StrictParametersView.as_view(), name="strict-parameters"),
    # ADR-035 F2 live surface (tests/playwright/test_model_form.py).
    path("model-form/", model_form_index, name="model-form-index"),
    path("model-form/<int:pk>/", ModelFormDemoView.as_view(), name="model-form"),
    # ADR-034 C2 live surface (tests/playwright/test_interactive_dropdown.py).
    path("interactive-dropdown/", InteractiveDropdownView.as_view(), name="interactive-dropdown"),
    # ADR-034 C3 live surface (tests/playwright/test_interactive_collection.py).
    path(
        "interactive-acceptance/",
        InteractiveAcceptanceView.as_view(),
        name="interactive-acceptance",
    ),
    # ADR-037 row 20 live surface (tests/playwright/test_embedded_directives.py).
    path("embedded-directives/", EmbeddedDirectivesView.as_view(), name="embedded-directives"),
    # #3252 live surface (tests/playwright/test_multi_view.py).
    path("multi-view/", MultiViewPage.as_view(), name="multi-view"),
    path(
        "interactive-collection/",
        InteractiveCollectionView.as_view(),
        name="interactive-collection",
    ),
    # Table-selection canary (#2781) - selectable TableComponent multi-select.
    path("table-select/", TableSelectView.as_view(), name="table-select"),
    path("todo/", TodoView.as_view(), name="todo"),
    path("chat/", ChatView.as_view(), name="chat"),
    path("performance/", PerformanceTestView.as_view(), name="performance"),
    path("datatable/", ProductDataTableView.as_view(), name="datatable"),
    # Component Demos
    path("rust-components/", RustComponentsDemo.as_view(), name="rust-components"),
    path("components-only/", ComponentsOnlyDemo.as_view(), name="components-only"),
    path("no-template/", NoTemplateDemo.as_view(), name="no-template"),
    path("unified-components/", ComponentsDemoView.as_view(), name="unified-components"),
    path("toast/", toast_demo, name="toast"),
    path("dropdown/", DropdownDemo.as_view(), name="dropdown"),
    path("navbar/", NavBarDemoView.as_view(), name="navbar"),
    path("offcanvas/", OffcanvasDemoView.as_view(), name="offcanvas"),
    path("component-showcase/", ComponentShowcaseView.as_view(), name="component-showcase"),
    # State Management Demos (Phase 2)
    path("debounce/", DebounceSearchView.as_view(), name="debounce"),
    path("throttle/", ThrottleScrollView.as_view(), name="throttle"),
    # State Management Demos (Phase 3)
    path("optimistic-todo/", OptimisticTodoView.as_view(), name="optimistic-todo"),
    path("optimistic-counter/", OptimisticCounterView.as_view(), name="optimistic-counter"),
    # Component System Demo (Phase 4)
    path("components/", ComponentDemoView.as_view(), name="components"),
    # State Management Demos (Phase 5)
    path("cache/", CacheDemoView.as_view(), name="cache"),
    path("smart-dashboard/", SmartDashboardView.as_view(), name="smart-dashboard"),
    # Kitchen Sink
    path("kitchen-sink/", KitchenSinkView.as_view(), name="kitchen-sink"),
    # PWA & Multi-Tenant Demos
    path("pwa/", PWADemoView.as_view(), name="pwa"),
    path("tenant/", TenantDemoView.as_view(), name="tenant"),
    path("tenant/<slug:tenant_id>/", TenantDemoView.as_view(), name="tenant-detail"),
    # What's New
    path("whats-new/0.4.2/", WhatsNew042View.as_view(), name="whats-new-042"),
    # v0.7.0 — server functions + dj-prefetch demo
    path("server-function/", ServerFunctionDemoView.as_view(), name="server-function"),
    # v0.7.0 — {% dj_activity %} (React 19.2 <Activity> parity)
    path("activity/", ActivityDemoView.as_view(), name="activity"),
    # v0.7.0 — streaming Markdown via {% djust_markdown %}
    path("markdown-stream/", MarkdownStreamDemoView.as_view(), name="markdown-stream"),
]
