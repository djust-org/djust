"""
Demo view for the stateless Badge and Button components.
"""

from djust import LiveView
from djust.decorators import event_handler
from djust.components.components import Badge, Button
from djust import state


class ComponentsDemoView(LiveView):
    """
    Badge and Button components, many of them on one page, and a counter.
    """

    exposure_policy = "explicit"
    badge_default = state()
    badge_muted = state()
    badge_success = state()
    badge_danger = state()
    badge_warning = state()
    badge_info = state()
    badge_sm = state()
    badge_md = state()
    badge_lg = state()
    btn_primary = state()
    btn_secondary = state()
    btn_success = state()
    btn_danger = state()
    btn_ghost = state()
    btn_link = state()
    btn_sm = state()
    btn_md = state()
    btn_lg = state()
    btn_disabled = state()
    badge_count = state()
    many_badges = state()
    count = state(0, persist="server")
    template = """
    {% load theme_tags %}
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>djust Components Demo</title>
        <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
        {% theme_head %}
        <link rel="stylesheet" href="/static/djust_components/components.css">
        <link rel="stylesheet" href="/static/djust_components/components-classes.css">
        <!-- Syntax highlighting -->
        <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/styles/github.min.css">
        <style>
            body { padding: 20px; }
            .demo-section { margin-bottom: 40px; }
            .component-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; }
            pre code.hljs { padding: 1em; border-radius: 4px; }
        </style>
    </head>
    <body>
        <div dj-root class="container">
            <h1>djust Components</h1>
            <p class="lead">Stateless components: build them in Python, print them in the template.</p>

            <!-- Badge Demos -->
            <div class="demo-section">
                <h2>Badge Component</h2>
                <p>Small labels in five colors and three sizes</p>

                <h4>Basic Badges</h4>
                <div class="mb-3">
                    {{ badge_default }} {{ badge_muted }} {{ badge_success }}
                    {{ badge_danger }} {{ badge_warning }} {{ badge_info }}
                </div>

                <h4>Sized Badges</h4>
                <div class="mb-3">
                    {{ badge_sm }} {{ badge_md }} {{ badge_lg }}
                </div>
            </div>

            <!-- Button Demos -->
            <div class="demo-section">
                <h2>Button Component</h2>
                <p>Buttons that can name the event handler they call</p>

                <h4>Basic Buttons</h4>
                <div class="mb-3">
                    {{ btn_primary }} {{ btn_secondary }} {{ btn_success }}
                    {{ btn_danger }} {{ btn_ghost }} {{ btn_link }}
                </div>

                <h4>Sized Buttons</h4>
                <div class="mb-3">
                    {{ btn_sm }} {{ btn_md }} {{ btn_lg }}
                </div>

                <h4>Disabled Button</h4>
                <div class="mb-3">
                    {{ btn_disabled }}
                </div>
            </div>

            <!-- Many components -->
            <div class="demo-section">
                <h2>Many Components</h2>
                <p>{{ badge_count }} badges on one page:</p>

                <div class="component-grid">
                    {% for badge in many_badges %}
                        {{ badge }}
                    {% endfor %}
                </div>
            </div>

            <!-- Interactive Counter (uses LiveView) -->
            <div class="demo-section">
                <h2>Interactive Counter (LiveView)</h2>
                <p>This uses LiveView reactivity, not the simple components above</p>

                <div class="card">
                    <div class="card-body">
                        <h3>Count: {{ count }}</h3>
                        <button dj-click="increment" class="btn btn-primary">Increment</button>
                        <button dj-click="decrement" class="btn btn-secondary">Decrement</button>
                        <button dj-click="reset" class="btn btn-danger">Reset</button>

                        <div class="mt-3">
                            {% if count > 0 %}
                                {{ count_badge }}
                            {% endif %}
                        </div>
                    </div>
                </div>
            </div>

            <!-- Code Examples -->
            <div class="demo-section">
                <h2>Code Examples</h2>

                <h4>Badge Component</h4>
                <pre><code class="language-python">from djust.components.components import Badge

# Simple usage
badge = Badge("New", variant="success")
html = badge.render()

# In template: &#123;&#123; badge &#125;&#125;</code></pre>

                <h4>Button Component</h4>
                <pre><code class="language-python">from djust.components.components import Button

# Simple usage
button = Button("Click me", variant="success", size="lg")
html = button.render()

# In template: &#123;&#123; button &#125;&#125;</code></pre>

                <h4>LiveView with Components</h4>
                <pre><code class="language-python">from djust import LiveView
from djust.components.components import Badge, Button

class MyView(LiveView):
    def mount(self, request):
        # Create components
        self.status_badge = Badge("Active", variant="success")
        self.action_btn = Button("Click me", variant="primary")

    # In template:
    # &lt;div&gt;
    #     &#123;&#123; status_badge &#125;&#125;
    #     &#123;&#123; action_btn &#125;&#125;
    # &lt;/div&gt;</code></pre>
            </div>
        </div>

        <!-- Include LiveView client -->
        <script src="/static/djust/client.js"></script>

        <!-- Syntax highlighting -->
        <script src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/highlight.min.js"></script>
        <script src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/languages/python.min.js"></script>
        <script>hljs.highlightAll();</script>
    </body>
    </html>
    """

    def mount(self, request):
        """Initialize component demos"""

        # Badge variants
        self.badge_default = Badge("Default")
        self.badge_muted = Badge("Muted", variant="muted")
        self.badge_success = Badge("Success", variant="success")
        self.badge_danger = Badge("Danger", variant="danger")
        self.badge_warning = Badge("Warning", variant="warning")
        self.badge_info = Badge("Info", variant="info")

        # Sized badges
        self.badge_sm = Badge("Small", variant="info", size="sm")
        self.badge_md = Badge("Medium", variant="info", size="md")
        self.badge_lg = Badge("Large", variant="info", size="lg")

        # Button variants
        self.btn_primary = Button("Primary", variant="primary")
        self.btn_secondary = Button("Secondary", variant="secondary")
        self.btn_success = Button("Success", variant="success")
        self.btn_danger = Button("Danger", variant="danger")
        self.btn_ghost = Button("Ghost", variant="ghost")
        self.btn_link = Button("Link", variant="link")

        # Sized buttons
        self.btn_sm = Button("Small", variant="primary", size="sm")
        self.btn_md = Button("Medium", variant="primary", size="md")
        self.btn_lg = Button("Large", variant="primary", size="lg")

        # Disabled button
        self.btn_disabled = Button("Disabled", variant="secondary", disabled=True)

        # Many components
        self.badge_count = 100
        self.many_badges = [
            Badge(f"Item {i}", variant=["default", "muted", "success", "info"][i % 4])
            for i in range(self.badge_count)
        ]

        # Interactive counter (LiveView state)
        self.count = 0

    def get_context_data(self):
        """Return context with dynamic count badge"""
        context = super().get_context_data()

        # Create count badge dynamically based on count
        if self.count > 0:
            variant = "success" if self.count <= 5 else "warning" if self.count <= 10 else "danger"
            context['count_badge'] = Badge(f"Count: {self.count}", variant=variant)

        return context

    # Event handlers for interactive counter
    @event_handler
    def increment(self):
        """Increment counter"""
        self.count += 1

    @event_handler
    def decrement(self):
        """Decrement counter"""
        if self.count > 0:
            self.count -= 1

    @event_handler
    def reset(self):
        """Reset counter"""
        self.count = 0
