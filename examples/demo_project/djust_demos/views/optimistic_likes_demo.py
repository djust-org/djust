"""Optimistic writes to browser-local state: confirmed, refused and failed."""

from djust import LiveView, event_handler, state
from djust.js import JS

POSTS = (
    ("ok", "The server agrees"),
    ("locked", "The server keeps its own value"),
    ("broken", "The handler fails"),
)


class OptimisticLikesDemoView(LiveView):
    """Each button guesses its next state; only the first guess is right."""

    template_name = "demos/optimistic_likes.html"
    exposure_policy = "explicit"
    login_required = False  # The public demo only renders synthetic content.
    # The page-POST fallback keeps only persisted state between events.
    liked = state(default_factory=list, persist="server", render=False)

    def get_context_data(self, **kwargs):
        return {
            **super().get_context_data(**kwargs),
            "posts": [
                {
                    "name": name,
                    "title": title,
                    "liked": name in self.liked,
                    "toggle": JS.toggle_local("liked", optimistic=True)
                    .push("toggle_like", value={"name": name})
                    .to_json(),
                }
                for name, title in POSTS
            ],
        }

    @event_handler()
    def toggle_like(self, name: str) -> None:
        """Change the first post, leave the second alone, fail for the third."""
        if name == "broken":
            raise RuntimeError("This demo handler always fails.")
        if name == "ok":
            self.liked = [] if name in self.liked else [name]
